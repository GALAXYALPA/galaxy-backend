from datetime import datetime, timedelta, timezone
from decimal import Decimal
from urllib.parse import urlsplit
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.bytid import lock_user
from app.auth.ngn import has_ngn_eligibility
from app.core.config import settings
from app.models.finance import FinanceJournal
from app.models.paystack import PaystackCustomer, PaystackDeposit, PaystackEvent, PaystackVirtualAccount
from app.models.user import User
from app.models.wallet import Wallet
from sqlalchemy.engine import make_url
from app.paystack.client import REFERENCE, api, enabled
from app.paystack.customers import customer_record, provider_id, reconcile_account
from app.wallet.service import WalletService
from app.services.finance import post_journal


def ngn_wallet(db: Session, user_id: UUID, *, lock: bool = False) -> Wallet:
    query = select(Wallet).where(Wallet.user_id == user_id, Wallet.currency == "NGN")
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    wallet = db.scalar(query)
    if wallet is None:
        raise HTTPException(409, "NGN wallet unavailable.")
    return wallet


def summary(row: PaystackDeposit, *, checkout: bool = False) -> dict:
    result = {
        "reference": row.reference, "mode": row.mode, "source": row.source,
        "amount_kobo": row.amount_kobo, "currency": "NGN", "status": row.status,
        "under_review": row.review, "transaction_id": row.transaction_id,
        "provider_fee_kobo": row.provider_fee_kobo,
        "created_at": row.created_at,
    }
    if checkout:
        result["authorization_url"] = row.checkout_url
    return result


def initialize(db: Session, user: User, key: str, kobo: int, channels: list[str]) -> PaystackDeposit:
    current = enabled()
    # Serialize requests by customer before checking idempotency. This closes
    # the race where two concurrent submissions could both create a local row.
    if not lock_user(db, user.id) or not has_ngn_eligibility(db, user.id):
        raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
    wallet = ngn_wallet(db, user.id)
    if wallet.status.lower() != "active":
        raise HTTPException(409, "NGN wallet is inactive.")
    channel_key = ",".join(sorted(channels))
    row = db.scalar(select(PaystackDeposit).where(
        PaystackDeposit.user_id == user.id, PaystackDeposit.mode == current,
        PaystackDeposit.idempotency_key == key,
    ))
    if row and (row.amount_kobo != kobo or row.channels != channel_key):
        raise HTTPException(409, "Idempotency key already used for a different deposit.")
    if row and (row.checkout_url or row.status != "pending"):
        return row
    if row is None:
        if not settings.PAYSTACK_MIN_KOBO <= kobo <= settings.PAYSTACK_MAX_KOBO:
            raise HTTPException(422, "Deposit amount is outside the configured limits.")
        _reconcile_customer_pending(db, user.id, current)
        # Reconciliation commits each independently verified payment. Those
        # commits release the customer row lock, so reacquire it before creating
        # a fresh intent and revalidate the wallet under the serialized lock.
        if not lock_user(db, user.id) or not has_ngn_eligibility(db, user.id):
            raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
        wallet = ngn_wallet(db, user.id)
        if wallet.status.lower() != "active":
            raise HTTPException(409, "NGN wallet is inactive.")
        customer = customer_record(db, user)
        row = PaystackDeposit(
            reference="ALPA-" + uuid4().hex, user_id=user.id, wallet_id=wallet.id, mode=current,
            customer_code=customer.code, amount_kobo=kobo, source="checkout", status="pending",
            idempotency_key=key, channels=channel_key,
        )
        db.add(row)
        db.commit()
        if not lock_user(db, user.id) or not has_ngn_eligibility(db, user.id):
            raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
        db.refresh(row)
        if row.checkout_url or row.status != "pending":
            return row

    # The reference is committed before contacting Paystack. Every retry uses it.
    customer = db.get(PaystackCustomer, (user.id, current))
    data = api("POST", "/transaction/initialize", json={
        "email": customer.email, "amount": str(row.amount_kobo), "currency": "NGN",
        "reference": row.reference, "channels": sorted(channels),
    })
    url = data.get("authorization_url") if isinstance(data, dict) else None
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
    except ValueError:
        parts = None
    if (
        not parts or parts.scheme != "https" or parts.netloc != "checkout.paystack.com"
        or len(url) > 600 or data.get("reference") != row.reference
    ):
        raise HTTPException(502, "Paystack did not return a matching checkout link.")
    row.checkout_url = url
    return row


def _reconcile_customer_pending(db: Session, user_id: UUID, current: str) -> None:
    """Verify old unfinished customer attempts before creating a fresh intent.

    Unknown provider outcomes are retained for the durable reconciliation
    worker and do not block a new deliberate payment. Successful older attempts
    are finalized here before the new reference is created.
    """
    references = db.scalars(select(PaystackDeposit.reference).where(
        PaystackDeposit.user_id == user_id,
        PaystackDeposit.mode == current,
        PaystackDeposit.source == "checkout",
        PaystackDeposit.status == "pending",
    ).order_by(PaystackDeposit.created_at.asc(), PaystackDeposit.reference.asc())
      .limit(settings.PAYSTACK_DEPOSIT_RECONCILE_BATCH)).all()
    for reference in references:
        try:
            finalize(db, reference, owner=user_id)
            db.commit()
        except HTTPException:
            # An uncertain/provider-error result must remain pending. It is not
            # discarded and the scheduled reconciler will retry it.
            db.rollback()
            if not lock_user(db, user_id):
                raise HTTPException(409, "Could not reconcile earlier payment attempts.") from None


def verify_data(reference: str) -> dict | None:
    if not REFERENCE.fullmatch(reference):
        raise HTTPException(400, "Invalid Paystack transaction reference.")
    data = api("GET", f"/transaction/verify/{reference}", missing_ok=True)
    if data is not None and (
        not isinstance(data, dict) or data.get("reference") != reference or data.get("domain") != enabled()
    ):
        raise HTTPException(502, "Paystack returned a mismatched transaction.")
    return data


def risk_notice(db: Session, current: str, reference: str, identifier: int) -> bool:
    return db.scalar(
        select(PaystackEvent.id).where(
            PaystackEvent.mode == current,
            or_(PaystackEvent.reference == reference, PaystackEvent.provider_id == identifier),
            or_(PaystackEvent.kind.like("charge.dispute.%"), PaystackEvent.kind.like("refund.%")),
            PaystackEvent.kind != "refund.failed",
        ).limit(1)
    ) is not None


def _isolated_test_wallet_credit_enabled(db: Session) -> bool:
    """Constrain sandbox wallet credits to disposable loopback PostgreSQL DBs."""
    if not settings.PAYSTACK_TEST_WALLET_CREDIT_ENABLED or settings.ALPA_HOSTED_SECURITY:
        return False
    try:
        url = make_url(db.get_bind().url)
    except (AttributeError, TypeError, ValueError):
        return False
    return (
        url.get_backend_name() == "postgresql"
        and url.host in {"127.0.0.1", "localhost"}
        and bool(url.database and url.database.startswith("phase2_test_"))
    )


def finalize(
    db: Session, reference: str, *, owner: UUID | None = None, release: bool = False,
    compliance: bool = False, expected_id: int | None = None,
) -> PaystackDeposit | None:
    current = enabled()
    row = db.get(PaystackDeposit, reference)
    if row is not None and (row.mode != current or (owner and row.user_id != owner)):
        raise HTTPException(404, "Deposit not found.")
    if owner and row is None:
        raise HTTPException(404, "Deposit not found.")
    data = verify_data(reference)
    if not data:
        if row is not None:
            row.checked_at = datetime.now(timezone.utc)
        return row

    identifier = provider_id(data.get("id"))
    details = data.get("customer")
    code = details.get("customer_code") if isinstance(details, dict) else None
    customer = db.scalar(select(PaystackCustomer).where(
        PaystackCustomer.mode == current, PaystackCustomer.code == code,
    )) if isinstance(code, str) else None
    amount = data.get("amount")
    if (
        identifier is None or (expected_id is not None and identifier != expected_id)
        or type(amount) is not int or not 0 < amount < 2**63 or data.get("currency") != "NGN"
        or customer is None or provider_id(details.get("id")) != customer.provider_id
        or (row and (row.user_id != customer.user_id or row.customer_code != code or row.amount_kobo != amount))
    ):
        raise HTTPException(409, "Paystack payment details require review.")
    active = lock_user(db, customer.user_id)
    row = db.scalar(select(PaystackDeposit).where(PaystackDeposit.reference == reference)
                    .with_for_update().execution_options(populate_existing=True))
    if row is not None and (row.provider_id not in (None, identifier) or row.user_id != customer.user_id):
        raise HTTPException(409, "Paystack payment conflicts with the recorded deposit.")
    existing = db.scalar(select(PaystackDeposit.reference).where(
        PaystackDeposit.mode == current, PaystackDeposit.provider_id == identifier,
    ))
    if existing is not None and existing != reference:
        raise HTTPException(409, "Paystack payment already has a different reference.")

    wallet = ngn_wallet(db, customer.user_id, lock=True)
    state = data.get("status")
    if row is not None:
        row.checked_at = datetime.now(timezone.utc)
        if row.wallet_id != wallet.id:
            raise HTTPException(409, "Paystack deposit wallet has changed.")
        if state == "reversed":
            row.provider_id = identifier
            row.review = row.transaction_id is not None and row.adjustment_id is None
            if row.transaction_id is None:
                row.status = "reversed"
            return row
    if (isinstance(state, str) and state in {"failed", "abandoned", "cancelled", "expired"}
            and row is not None and row.transaction_id is None and row.status == "pending"):
        row.status = "failed"
    if state != "success":
        return row

    account_active = True
    channel = data.get("channel")
    if row is not None and row.source == "checkout":
        if channel not in row.channels.split(","):
            raise HTTPException(409, "Paystack payment channel differs from the checkout intent.")
    else:
        authorization = data.get("authorization")
        number = authorization.get("receiver_bank_account_number") if isinstance(authorization, dict) else None
        authorization_channel = authorization.get("channel") if isinstance(authorization, dict) else None
        account = db.get(PaystackVirtualAccount, (customer.user_id, current))
        if account is None or account.provider_id is None:
            account = reconcile_account(db, customer)
        if (
            "dedicated_nuban" not in (channel, authorization_channel)
            or account is None or account.provider_id is None
            or account.customer_code != code or not number or account.number != number
        ):
            raise HTTPException(409, "Paystack virtual account does not match the payment.")
        account_active = account.status == "active"
        if row is None:
            row = PaystackDeposit(
                reference=reference, mode=current, user_id=customer.user_id, wallet_id=wallet.id,
                customer_code=code, amount_kobo=amount, source="virtual_account", status="pending",
            )
            db.add(row)
            db.flush()

    row.provider_id = identifier
    row.checked_at = datetime.now(timezone.utc)
    fees = data.get("fees")
    if type(fees) is int and 0 <= fees <= amount:
        if row.provider_fee_kobo is not None and row.provider_fee_kobo != fees:
            row.review = True
        else:
            row.provider_fee_kobo = fees
    if risk_notice(db, current, reference, identifier) and row.adjustment_id is None and row.status != "reversed":
        row.review = True
    if row.transaction_id is not None or row.status == "reversed":
        return row
    if current == "test":
        if not _isolated_test_wallet_credit_enabled(db):
            row.status = "test_verified"
            return row
        # This optional path exists only for isolated integration testing. It
        # must satisfy the same customer eligibility and wallet checks as a
        # normal credit. The durable provider ID and unique transaction
        # reference keep duplicate verification idempotent.
        if (row.source != "checkout" or not active or not has_ngn_eligibility(db, customer.user_id)
                or wallet.status.lower() != "active" or row.review):
            row.status = "test_verified"
            return row
        credit = WalletService.credit(
            db, wallet_id=wallet.id, amount=Decimal(amount).scaleb(-2),
            reference=f"PS-TEST-{identifier}", provider="paystack_test",
            provider_reference=reference, description="Isolated Paystack sandbox deposit",
        )
        db.flush()
        row.transaction_id = credit.id
        row.status = "test_credited"
        return row
    approved = active and has_ngn_eligibility(db, customer.user_id)
    if (
        row.review or wallet.status.lower() != "active"
        or (row.status == "held" and not release)
        or (not approved and not compliance)
        or (row.source == "virtual_account" and not compliance
            and (not account_active or not settings.PAYSTACK_DVA_ENABLED
                 or not settings.PAYSTACK_MIN_KOBO <= amount <= settings.PAYSTACK_MAX_KOBO))
    ):
        row.status = "held"
        return row
    if settings.ACCOUNTING_POSTING_ENABLED:
        if db.get(FinanceJournal, "accounting-opening") is None:
            row.status = "held"
            return row
        post_journal(db, reference=f"paystack-deposit-{identifier}", kind="paystack_deposit",
                     description="Authoritatively verified Paystack deposit pending settlement",
                     entries={"pending_settlement": amount, "customer_liability": -amount})
    credit = WalletService.credit(
        db, wallet_id=wallet.id, amount=Decimal(amount).scaleb(-2), reference=f"PS-{identifier}",
        provider="paystack", provider_reference=reference, description="Paystack NGN deposit",
    )
    db.flush()
    row.transaction_id = credit.id
    row.status = "credited"
    return row
