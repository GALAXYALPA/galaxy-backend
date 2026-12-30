from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Protocol
from uuid import UUID

from fastapi import Depends, HTTPException
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.v1.routes.pricing import PriceTerms, versions
from app.bigisub.catalogue import UtilityProduct
from app.core.config import settings
from app.database.database import get_db
from app.models.product_price import ProductPriceVersion
from app.models.bigisub_catalogue import BigisubCatalogueProduct
from app.auth.transaction_pin import check_transaction_pin
from app.bigisub.errors import ProviderUncertain
from app.auth.ngn import has_ngn_eligibility
from app.models.transaction import Transaction
from app.models.user import User
from app.models.utility_intent import UtilityIntent
from app.models.wallet import Wallet
from app.services.finance import post_journal
from app.wallet.service import WalletService, ensure_spendable


SERVICE_TYPES = frozenset({"airtime", "data", "electricity", "cable", "exam", "recharge", "smile", "betting"})
ACTIVE = ("dispatching", "pending", "uncertain")
TERMINAL = ("fulfilled", "refunded")


@dataclass(frozen=True)
class PurchaseObservation:
    provider_id: str
    product: str
    recipient: str
    cost_kobo: int
    status: str
    fulfillment: dict[str, str] | None = None
    provider_cost_restored: bool = False
    placement_time: datetime | None = None


@dataclass(frozen=True)
class ProviderSubmission:
    reference: str
    private_receipt: dict | None = None
    verified_cost: bool = False
    verified_amount: bool = False


class PurchaseProvider(Protocol):
    def supports(self, product: str, recipient: str, face_kobo: int) -> bool: ...
    def available_balance_kobo(self) -> int: ...
    def submit(self, intent: UtilityIntent) -> str: ...
    def verify(self, provider_id: str) -> PurchaseObservation: ...


def purchase_provider(db: Session = Depends(get_db)) -> PurchaseProvider | None:
    if settings.ALPA_DEPLOYMENT_PREVIEW or not settings.BIGISUB_PURCHASES_ENABLED:
        return None
    from app.bigisub.adapter import BigisubAdapter
    from app.bigisub.transport import BigisubTransport
    from app.bigisub.vouchers import VoucherCipher

    key = settings.BIGISUB_VOUCHER_KEY.get_secret_value()
    pin = settings.BIGISUB_MERCHANT_PIN.get_secret_value()
    if not settings.BIGISUB_API_KEY or not pin:
        return None
    try:
        cipher = VoucherCipher(key) if key else None
        return BigisubAdapter(BigisubTransport(settings.BIGISUB_API_KEY), pin,
                              lambda product, version=None: product_spec(db, product, version),
                              lambda identifier: customer_profile(db, identifier), cipher,
                              approved_services=settings.BIGISUB_VERIFIED_SERVICES.split(","))
    except ValueError:
        return None


def product_spec(db: Session, product: str, version: int | None) -> UtilityProduct | None:
    row = db.scalar(versions(product).limit(1)) if version is None else db.get(ProductPriceVersion, (product, version))
    if row is None or (version is None and not row.terms["active"]) or row.terms.get("utility") is None:
        return None
    return UtilityProduct.model_validate(row.terms["utility"])


def customer_profile(db: Session, identifier: UUID) -> dict:
    user = db.get(User, identifier)
    if user is None:
        raise ProviderUncertain()
    return {"phone": user.phone, "email": user.email,
            "name": " ".join(part for part in (user.first_name, user.last_name) if part)}


def preflight(provider, intent):
    validate = getattr(provider, "preflight", None)
    if validate is None:
        return None
    try:
        return validate(intent.product, intent.recipient, intent.face_kobo, intent.user_id, intent.price_version)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ProviderUncertain as exc:
        raise HTTPException(502, "The provider could not verify the utility request.") from exc


def assert_supplier_liquidity(db: Session, provider: PurchaseProvider, cost_kobo: int) -> None:
    """Serialize supplier balance checks and hold active utility reservations.

    The transaction-scoped advisory lock makes this check atomic across backend
    workers. The provider's pending amount is already removed from its spendable
    balance. Locally reserved submissions without a provider reference are also
    held back while the local purchase is still active. This is conservative
    when a provider's pending-amount snapshot also includes that transaction,
    but cannot overstate spendable supplier funds during provider propagation.
    """
    try:
        if db.get_bind().dialect.name != "postgresql":
            raise HTTPException(503, "Supplier liquidity checks require PostgreSQL locking.")
        db.execute(text("SELECT pg_advisory_xact_lock(914013606)"))
        get_balance = getattr(provider, "available_balance_kobo", None)
        if get_balance is None:
            raise ProviderUncertain()
        available_kobo = get_balance()
        if type(available_kobo) is not int or available_kobo < 0:
            raise ProviderUncertain()
        reserved_active_kobo = db.scalar(
            select(func.coalesce(func.sum(UtilityIntent.cost_kobo), 0)).where(
                UtilityIntent.state.in_(("dispatching", "pending", "uncertain")),
            )
        ) or 0
        if available_kobo < reserved_active_kobo + cost_kobo:
            raise HTTPException(503, "BigiSub merchant liquidity is insufficient for this purchase.")
    except HTTPException:
        raise
    except ProviderUncertain as exc:
        raise HTTPException(503, "BigiSub merchant liquidity could not be verified.") from exc


def locked_intent(db: Session, identifier: UUID, user_id: UUID | None = None) -> UtilityIntent:
    query = select(UtilityIntent).where(UtilityIntent.id == identifier)
    if user_id is not None:
        query = query.where(UtilityIntent.user_id == user_id)
    row = db.scalar(query.with_for_update().execution_options(populate_existing=True))
    if row is None:
        raise HTTPException(404, "Utility purchase not found.")
    return row


def quote(db: Session, user: User, product: str, recipient: str, face: int) -> UtilityIntent:
    row = db.scalar(versions(product).limit(1))
    if row is None or not row.terms["active"]:
        raise HTTPException(404, "Pricing is unavailable for this product.")
    catalogue = db.get(BigisubCatalogueProduct, product)
    if catalogue is None or not catalogue.provider_available or catalogue.provider_disabled:
        raise HTTPException(404, "This supplier product is unavailable or has not been synchronized.")
    terms = PriceTerms.model_validate(row.terms)
    if not terms.minimum_kobo <= face <= terms.maximum_kobo:
        raise HTTPException(422, "Order amount is outside the product limits.")
    if terms.provider_cost_kobo is None and terms.utility is None:
        raise HTTPException(409, "Verified provider cost is required for this product.")
    if terms.utility is not None and not terms.utility.accepts_recipient(recipient):
        raise HTTPException(422, "Invalid recipient for this utility product.")
    selling, total = terms.calculate(face)
    effective_provider_cost = (catalogue.provider_cost_kobo if catalogue.provider_cost_kobo is not None
                               else terms.cost(face))
    if total < effective_provider_cost + terms.minimum_profit_kobo:
        raise HTTPException(409, "Supplier cost changed. This product is paused until an administrator reviews pricing.")
    if total > 10**15:
        raise HTTPException(422, "Order total exceeds supported precision.")
    intent = UtilityIntent(
        user_id=user.id, product=product, price_version=row.version, recipient=recipient,
        face_kobo=face, cost_kobo=effective_provider_cost, selling_kobo=selling,
        fee_kobo=terms.fee_kobo, state="quoted",
        expires_at=datetime.now(timezone.utc) + timedelta(minutes=5),
    )
    db.add(intent)
    db.flush()
    return intent


def reserve(
    db: Session, user: User, identifier: UUID, pin: str, provider: PurchaseProvider,
) -> tuple[UtilityIntent, bool, object | None]:
    if not settings.BIGISUB_LIVE_DISPATCH_ENABLED:
        raise HTTPException(503, "Live utility purchases are paused. You can browse approved prices, but no supplier transaction will be sent.")
    check_transaction_pin(db, user, pin)
    if not has_ngn_eligibility(db, user.id):
        raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
    intent = locked_intent(db, identifier, user.id)
    if intent.state != "quoted":
        return intent, False, None
    latest = db.scalar(versions(intent.product).limit(1))
    if (intent.expires_at <= datetime.now(timezone.utc) or latest is None
            or latest.version != intent.price_version or not latest.terms["active"]):
        raise HTTPException(409, "Utility quote expired or pricing changed. Request a new quote.")
    catalogue = db.get(BigisubCatalogueProduct, intent.product)
    if catalogue is None or not catalogue.provider_available or catalogue.provider_disabled:
        raise HTTPException(409, "Supplier product is unavailable. Request a new quote after catalogue review.")
    if catalogue.provider_cost_kobo is not None and catalogue.provider_cost_kobo != intent.cost_kobo:
        raise HTTPException(409, "Supplier cost changed after this quote. Request a new quote before confirming.")
    if catalogue.provider_cost_kobo is not None and intent.total < catalogue.provider_cost_kobo + int(latest.terms.get("minimum_profit_kobo", 0)):
        raise HTTPException(409, "Supplier cost changed. This product is paused until an administrator reviews pricing.")
    if not provider.supports(intent.product, intent.recipient, intent.face_kobo):
        raise HTTPException(503, "This utility product is unavailable.")
    open_order = db.scalar(select(UtilityIntent.id).where(
        UtilityIntent.user_id == user.id, UtilityIntent.product == intent.product,
        UtilityIntent.recipient == intent.recipient, UtilityIntent.state.in_(ACTIVE),
    ).limit(1))
    if open_order is not None:
        raise HTTPException(409, "A purchase for this product and recipient is awaiting reconciliation.")

    prepared = preflight(provider, intent)
    wallet = db.scalar(select(Wallet).where(Wallet.user_id == user.id).with_for_update()
                       .execution_options(populate_existing=True))
    if wallet is None or wallet.currency != "NGN" or wallet.status.lower() != "active":
        raise HTTPException(409, "An active NGN wallet is required.")
    if wallet.balance < Decimal(intent.total).scaleb(-2):
        raise HTTPException(400, "Insufficient wallet balance.")
    ensure_spendable(db, wallet.id)
    assert_supplier_liquidity(db, provider, intent.cost_kobo)
    reference = f"utility-{intent.id}"
    transaction = WalletService.debit(
        db, wallet_id=wallet.id, amount=Decimal(intent.total).scaleb(-2), reference=reference,
        transaction_type="utility_purchase", provider="bigisub", description="Utility funds reserved",
    )
    transaction.status = "pending"
    db.flush()
    post_journal(
        db, reference=f"{reference}-reserve", kind="utility_reservation", description="Utility reservation",
        entries={"customer_liability": intent.total, "utility_payable": -intent.total,
                 "provider_reserved": intent.cost_kobo, "provider_prepaid": -intent.cost_kobo},
    )
    intent.wallet_transaction = transaction.id
    intent.state = "dispatching"
    db.commit()
    return intent, True, prepared


def dispatch(db: Session, intent: UtilityIntent, provider: PurchaseProvider, prepared=None) -> UtilityIntent:
    identifier = intent.id
    if not settings.BIGISUB_LIVE_DISPATCH_ENABLED:
        row = locked_intent(db, identifier)
        # A previously reserved request is preserved for investigation. Never
        # convert a possible external submission into a refund just because
        # dispatch was administratively paused.
        if row.state == "dispatching":
            row.state = "uncertain"
            db.commit()
        return row
    try:
        submission = provider.submit(intent, prepared) if prepared is not None else provider.submit(intent)
        provider_id = submission.reference if isinstance(submission, ProviderSubmission) else submission
        if not isinstance(provider_id, str) or not 1 <= len(provider_id) <= 120:
            raise ProviderUncertain()
    except ProviderUncertain:
        row = locked_intent(db, identifier)
        if row.state == "dispatching":
            row.state = "uncertain"
            db.commit()
        return row
    row = locked_intent(db, identifier)
    other = db.scalar(select(UtilityIntent.id).where(UtilityIntent.provider_id == provider_id))
    if other is not None:
        row.state = "uncertain"
        db.commit()
        return row
    row.provider_id = provider_id
    row.state = "pending"
    if isinstance(submission, ProviderSubmission):
        row.fulfillment = {
            **(submission.private_receipt or {}),
            "submission_cost_verified": submission.verified_cost,
            "submission_amount_verified": submission.verified_amount,
            "submission_expected_amount_kobo": (
                row.face_kobo if row.product.split(".")[1] == "airtime" else row.cost_kobo
            ),
            "submission_supplier_cost_kobo": row.cost_kobo,
        }
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        row = locked_intent(db, identifier)
        row.state = "uncertain"
        db.commit()
        return row
    return reconcile(db, identifier, provider)


def reconcile(db: Session, identifier: UUID, provider: PurchaseProvider, *, restore: bool = False) -> UtilityIntent:
    row = db.get(UtilityIntent, identifier)
    if row is None:
        raise HTTPException(404, "Utility purchase not found.")
    if row.state not in ACTIVE or row.provider_id is None:
        return row
    provider_id = row.provider_id
    try:
        verify_intent = getattr(provider, "verify_intent", None)
        observation = verify_intent(row, restore=restore) if verify_intent else provider.verify(provider_id)
    except ProviderUncertain:
        return row
    row = locked_intent(db, identifier)
    if row.state in TERMINAL:
        return row
    if (observation.provider_id, observation.product, observation.recipient, observation.cost_kobo) != (
        provider_id, row.product, row.recipient, row.cost_kobo,
    ):
        row.state = "uncertain"
        db.commit()
        return row
    if observation.status not in ("successful", "failed"):
        return row
    if observation.status == "failed" and not observation.provider_cost_restored:
        row.state = "uncertain"
        db.commit()
        return row

    tx = db.get(Transaction, row.wallet_transaction, with_for_update=True)
    reference = f"utility-{row.id}"
    if observation.status == "successful":
        post_journal(
            db, reference=f"{reference}-settle", kind="utility_sale", description="Verified utility sale",
            entries={"utility_payable": row.total, "service_revenue": -row.total,
                     "provider_cost": row.cost_kobo, "provider_reserved": -row.cost_kobo},
        )
        tx.status = "completed"
        row.fulfillment = observation.fulfillment
        row.state = "fulfilled"
        from app.bigisub.adapter import BigisubAdapter
        from app.bigisub.transport import BigisubTransport
        from app.services.referrals import queue_reward

        if (type(provider) is BigisubAdapter and type(provider.wire) is BigisubTransport
                and provider.wire.is_live):
            queue_reward(db, row)
    else:
        refund = WalletService.credit(
            db, wallet_id=tx.wallet_id, amount=Decimal(row.total).scaleb(-2),
            reference=f"{reference}-refund", transaction_type="utility_refund",
            provider="bigisub", description="Provider-confirmed utility refund",
        )
        db.flush()
        post_journal(
            db, reference=f"{reference}-refund", kind="utility_refund", description="Verified utility failure",
            reverses=f"{reference}-reserve",
            entries={"utility_payable": row.total, "customer_liability": -row.total,
                     "provider_prepaid": row.cost_kobo, "provider_reserved": -row.cost_kobo},
        )
        tx.status = "failed"
        row.refund_transaction = refund.id
        row.state = "refunded"
    db.commit()
    return row
