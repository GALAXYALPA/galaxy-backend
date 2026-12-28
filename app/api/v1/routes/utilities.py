from datetime import datetime, timedelta, timezone
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StringConstraints
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.v1.routes.admin_finance import finance_operator
from app.auth.admin import require_super_admin
from app.auth.ngn import has_ngn_eligibility
from app.core.config import settings
from app.bigisub.catalogue import UtilityProduct
from app.auth.dependencies import get_current_user
from app.auth.transaction_pin import check_transaction_pin
from app.bigisub.purchases import (
    SERVICE_TYPES, ProviderUncertain, PurchaseProvider, dispatch, locked_intent,
    preflight, purchase_provider, quote, reconcile, reserve,
)
from app.database.database import get_db
from app.models.admin import Admin
from app.models.bigisub_catalogue import BigisubCatalogueProduct
from app.models.admin_audit_log import AdminAuditLog
from app.models.transaction import Transaction
from app.models.product_price import ProductPriceVersion
from app.models.user import User
from app.models.utility_intent import UtilityIntent
from app.services.admin_audit import create_admin_audit_log


router = APIRouter(tags=["Utilities"])


def customer_catalogue_price(terms: dict) -> dict:
    """Expose approved customer prices only, never supplier costs or rule details."""
    from app.api.v1.routes.pricing import PriceTerms

    current = PriceTerms.model_validate(terms)
    minimum_selling, minimum_total = current.calculate(current.minimum_kobo)
    fixed = current.minimum_kobo == current.maximum_kobo
    return {
        "selling_price_kobo": minimum_selling if fixed else None,
        "total_kobo": minimum_total if fixed else None,
        "minimum_total_kobo": minimum_total,
        "customer_fee_kobo": current.fee_kobo,
        "currency": "NGN",
    }


class QuoteBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    product: Annotated[str, StringConstraints(pattern=r"^bigisub\.[a-z]+\.[a-z0-9][a-z0-9._-]*$", max_length=100)]
    recipient: Annotated[str, StringConstraints(strip_whitespace=True, pattern=r"^[a-zA-Z0-9+._-]{4,64}$")]
    face_kobo: int = Field(strict=True, ge=1, le=10**15)


class ConfirmBody(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transaction_pin: SecretStr = Field(min_length=4, max_length=4)


def summary(row: UtilityIntent, *, reveal: bool = False, reveal_voucher: bool = False) -> dict:
    data = row.fulfillment or {}
    receipt = None
    if reveal and row.state == "fulfilled":
        if reveal_voucher and "sealed_voucher" in data:
            from app.bigisub.vouchers import VoucherCipher
            try:
                receipt = VoucherCipher(settings.BIGISUB_VOUCHER_KEY.get_secret_value()).open(row.id, data["sealed_voucher"])
            except ValueError:
                pass
        elif "submission_cost_verified" not in data:
            receipt = row.fulfillment
    return {
        "reference": row.id, "product": row.product, "price_version": row.price_version,
        "recipient_last4": row.recipient[-4:], "currency": "NGN",
        "face_kobo": row.face_kobo, "selling_kobo": row.selling_kobo, "fee_kobo": row.fee_kobo,
        "total_kobo": row.total, "status": row.state, "expires_at": row.expires_at,
        "created_at": row.created_at, "wallet_transaction": row.wallet_transaction,
        "refund_transaction": row.refund_transaction, "fulfillment": receipt,
        "voucher_available": row.state == "fulfilled" and "sealed_voucher" in data,
    }


@router.get("/utilities/products")
def products(
    response: Response, user: User = Depends(get_current_user), db: Session = Depends(get_db),
    provider: PurchaseProvider | None = Depends(purchase_provider),
):
    response.headers["Cache-Control"] = "no-store"
    latest = select(
        ProductPriceVersion.product, ProductPriceVersion.version, ProductPriceVersion.terms,
    ).where(ProductPriceVersion.product.like("bigisub.%")).distinct(ProductPriceVersion.product).order_by(
        ProductPriceVersion.product, ProductPriceVersion.version.desc(),
    ).subquery()
    result = []
    availability = getattr(provider, "product_available", None)
    for item in db.execute(select(latest)):
        catalogue = db.get(BigisubCatalogueProduct, item.product)
        if catalogue is None or not catalogue.provider_available or catalogue.provider_disabled:
            continue
        config = item.terms.get("utility")
        if (not item.terms["active"] or len(item.product.split(".")) < 3 or item.product.split(".")[1] not in SERVICE_TYPES
                or (not config and not item.terms.get("provider_cost_kobo"))):
            continue
        product = UtilityProduct.model_validate(config).public() if config else {}
        terms = item.terms
        from app.api.v1.routes.pricing import PriceTerms

        verified_terms = PriceTerms.model_validate(terms)
        selling, total = verified_terms.calculate(verified_terms.minimum_kobo)
        current_cost = catalogue.provider_cost_kobo
        if current_cost is not None and total < current_cost + verified_terms.minimum_profit_kobo:
            continue
        provider_service_ready = bool(provider and availability and config and availability(config["service"]))
        if not settings.BIGISUB_PURCHASES_ENABLED:
            unavailable_reason = "provider_purchases_disabled"
        elif not provider_service_ready:
            unavailable_reason = "service_not_verified_or_provider_configuration_unavailable"
        elif not settings.BIGISUB_LIVE_DISPATCH_ENABLED:
            unavailable_reason = "live_dispatch_paused"
        else:
            unavailable_reason = None
        minimum = terms["minimum_kobo"]
        maximum = terms["maximum_kobo"]
        result.append({"product": item.product, "minimum_kobo": minimum,
                       "maximum_kobo": maximum,
                       **customer_catalogue_price(terms), **product,
                       "purchase_available": unavailable_reason is None,
                       "purchase_unavailable_reason": unavailable_reason})
    return result


@router.post("/utilities/quote", status_code=201)
def quote_utility(
    body: QuoteBody, response: Response, user: User = Depends(get_current_user),
    db: Session = Depends(get_db), provider: PurchaseProvider | None = Depends(purchase_provider),
):
    response.headers["Cache-Control"] = "no-store"
    if body.product.split(".")[1] not in SERVICE_TYPES:
        raise HTTPException(404, "Utility product not found.")
    # The provider's readiness is explicit. A priced quote never authorizes a live purchase.
    provider_available = provider is not None and provider.supports(body.product, body.recipient, body.face_kobo)
    available = provider_available and settings.BIGISUB_LIVE_DISPATCH_ENABLED
    intent = quote(db, user, body.product, body.recipient, body.face_kobo)
    if provider_available and hasattr(provider, "preflight") and not has_ngn_eligibility(db, user.id):
        raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
    prepared = preflight(provider, intent) if provider_available else None
    validation = prepared[2] if prepared else None
    result = {**summary(intent), "purchase_available": available,
              "purchase_unavailable_reason": (None if available else
                  "provider_purchases_disabled" if not settings.BIGISUB_PURCHASES_ENABLED else
                  "live_dispatch_paused" if provider_available else
                  "service_not_verified_or_provider_configuration_unavailable"),
              "verified_recipient_name": validation.get("customer_name") if validation else None}
    db.commit()
    return result


@router.post("/utilities/purchases/{identifier}/confirm", status_code=202)
def confirm(
    identifier: UUID, body: ConfirmBody, response: Response, user: User = Depends(get_current_user),
    db: Session = Depends(get_db), provider: PurchaseProvider | None = Depends(purchase_provider),
):
    response.headers["Cache-Control"] = "no-store"
    if provider is None:
        raise HTTPException(503, "BigiSub provider configuration is unavailable for this service.")
    if not settings.BIGISUB_LIVE_DISPATCH_ENABLED:
        raise HTTPException(503, "Live utility purchases are paused. Your wallet will not be debited.")
    pin = body.transaction_pin.get_secret_value()
    if not pin.isascii() or not pin.isdecimal():
        raise HTTPException(422, "Enter a four-digit transaction PIN.")
    row, should_dispatch, prepared = reserve(db, user, identifier, pin, provider)
    return summary(dispatch(db, row, provider, prepared) if should_dispatch else row)


@router.get("/utilities/purchases")
def history(
    response: Response, offset: int = Query(0, ge=0), user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    return [summary(row) for row in db.scalars(select(UtilityIntent).where(
        UtilityIntent.user_id == user.id, UtilityIntent.state != "quoted",
    ).order_by(UtilityIntent.created_at.desc(), UtilityIntent.id.desc()).offset(offset).limit(50))]


def utility_reversal_credit(db: Session, identifier: UUID):
    return db.scalar(select(Transaction.id).where(
        Transaction.reference == f"utility-{identifier}-reversal",
        Transaction.transaction_type == "utility_refund", Transaction.provider == "bigisub",
    ))


@router.get("/utilities/purchases/{identifier}")
def detail(
    identifier: UUID, response: Response, user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    row = db.get(UtilityIntent, identifier)
    if row is None or row.user_id != user.id:
        raise HTTPException(404, "Utility purchase not found.")
    if reversal := utility_reversal_credit(db, row.id):
        return {**summary(row), "status": "refunded", "voucher_available": False, "refund_transaction": reversal}
    return summary(row, reveal=True)


@router.post("/utilities/purchases/{identifier}/voucher")
def reveal_voucher(
    identifier: UUID, body: ConfirmBody, response: Response,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    row = db.get(UtilityIntent, identifier)
    if row is None or row.user_id != user.id or row.state != "fulfilled" or not (row.fulfillment or {}).get("sealed_voucher") or utility_reversal_credit(db, identifier):
        raise HTTPException(404, "Voucher not found.")
    if not has_ngn_eligibility(db, user.id):
        raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
    pin = body.transaction_pin.get_secret_value()
    if not pin.isascii() or not pin.isdecimal():
        raise HTTPException(422, "Enter a four-digit transaction PIN.")
    check_transaction_pin(db, user, pin)
    result = summary(row, reveal=True, reveal_voucher=True)["fulfillment"]
    if result is None:
        raise HTTPException(503, "Voucher could not be opened.")
    db.commit()
    return {"fulfillment": result}


@router.get("/admin/utilities/catalogue")
def admin_catalogue(
    response: Response, offset: int = Query(0, ge=0), admin: Admin = Depends(finance_operator),
    db: Session = Depends(get_db), provider: PurchaseProvider | None = Depends(purchase_provider),
):
    response.headers["Cache-Control"] = "no-store"
    rows = db.execute(select(ProductPriceVersion.product, ProductPriceVersion.version, ProductPriceVersion.terms)
                      .where(ProductPriceVersion.product.like("bigisub.%")).distinct(ProductPriceVersion.product)
                      .order_by(ProductPriceVersion.product, ProductPriceVersion.version.desc()).offset(offset).limit(100))
    availability = getattr(provider, "product_available", lambda _: False)
    result = []
    for row in rows:
        service = (row.terms.get("utility") or {}).get("service")
        provider_verified = bool(row.terms.get("utility") and row.terms["active"]
                                 and service and availability(service))
        available = provider_verified and settings.BIGISUB_LIVE_DISPATCH_ENABLED
        reason = None if available else (
            "live_dispatch_paused" if provider_verified else
            "service_not_verified_or_provider_configuration_unavailable"
        )
        result.append({"product": row.product, "version": row.version, "terms": row.terms,
                       "provider_service_verified": provider_verified,
                       "live_dispatch_enabled": settings.BIGISUB_LIVE_DISPATCH_ENABLED,
                       "purchase_available": available,
                       "purchase_unavailable_reason": reason})
    return result


@router.get("/admin/utilities/discovery/{service}")
def provider_catalogue(
    service: str, response: Response, admin: Admin = Depends(finance_operator),
    provider: PurchaseProvider | None = Depends(purchase_provider),
):
    response.headers["Cache-Control"] = "no-store"
    if service not in SERVICE_TYPES:
        raise HTTPException(404, "Utility service not found.")
    discover = getattr(provider, "discover", None)
    if discover is None:
        raise HTTPException(503, "Merchant catalogue access is disabled.")
    try:
        return {"service": service, "items": discover(service)}
    except ProviderUncertain as exc:
        raise HTTPException(502, "The provider catalogue is temporarily unavailable.") from exc


@router.get("/admin/utilities/purchases")
def admin_history(
    offset: int = Query(0, ge=0),
    status: Annotated[str | None, Query(pattern=r"^(dispatching|pending|uncertain|fulfilled|refunded)$")] = None,
    admin: Admin = Depends(finance_operator), db: Session = Depends(get_db),
):
    query = select(UtilityIntent).where(UtilityIntent.state != "quoted")
    if status is not None:
        query = query.where(UtilityIntent.state == status)
    return [
        {**summary(row), "fulfillment": None, "provider_id": row.provider_id, "user_id": row.user_id,
         "provider_cost_kobo": row.cost_kobo,
         "recognized_gross_profit_kobo": row.total - row.cost_kobo if row.state == "fulfilled" else None}
        for row in db.scalars(query.order_by(UtilityIntent.created_at.desc(), UtilityIntent.id.desc())
                             .offset(offset).limit(50))
    ]


@router.post("/admin/utilities/purchases/{identifier}/reconcile")
def reconcile_utility(
    identifier: UUID, request: Request, admin: Admin = Depends(finance_operator),
    db: Session = Depends(get_db), provider: PurchaseProvider | None = Depends(purchase_provider),
):
    if provider is None:
        raise HTTPException(503, "The utility reconciliation adapter is unavailable.")
    row = db.get(UtilityIntent, identifier)
    if row is None or row.state == "quoted":
        raise HTTPException(404, "Utility purchase not found.")
    if row.provider_id is None:
        raise HTTPException(409, "No verified provider transaction identifier is available.")
    create_admin_audit_log(
        db, admin, "utility_reconciliation_requested", "utility_purchase", str(identifier), request=request,
    )
    db.commit()
    result = summary(reconcile(db, identifier, provider, restore=True))
    return {**result, "fulfillment": None}


class RecoveryProposal(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_reference: Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9._:-]{1,120}$")]
    evidence_reference: Annotated[str, StringConstraints(strip_whitespace=True, min_length=5, max_length=150)]


def unresolved_intent(db: Session, identifier: UUID) -> tuple[UtilityIntent, datetime]:
    row = locked_intent(db, identifier)
    if row.provider_id is not None or row.state not in ("dispatching", "uncertain"):
        raise HTTPException(409, "A purchase without a provider reference is required.")
    transaction = db.get(Transaction, row.wallet_transaction)
    now = datetime.now(timezone.utc)
    if transaction is None or (row.state == "dispatching" and transaction.created_at > now - timedelta(minutes=5)):
        raise HTTPException(409, "Wait for in-flight dispatch to finish.")
    return row, transaction.created_at


def confirm_candidate(provider, row, candidate_id, reservation_start) -> None:
    search = getattr(provider, "recover_candidates", None)
    if search is None:
        raise HTTPException(503, "Authoritative provider history search is unavailable.")
    try:
        candidates = search(row, reservation_start)
        verify_intent = getattr(provider, "verify_intent", None)
        verified = verify_intent(row, reference=candidate_id) if verify_intent else provider.verify(candidate_id)
    except ProviderUncertain as exc:
        raise HTTPException(502, "Provider evidence could not be verified.") from exc
    expected = (candidate_id, row.product, row.recipient, row.cost_kobo)
    if (
        len(candidates) != 1 or candidates[0] != candidate_id
        or (verified.provider_id, verified.product, verified.recipient, verified.cost_kobo) != expected
        or verified.placement_time is None or verified.placement_time.utcoffset() is None
        or not reservation_start <= verified.placement_time <= datetime.now(timezone.utc) + timedelta(seconds=30)
    ):
        raise HTTPException(409, "Provider history did not uniquely match this reservation.")


@router.post("/admin/utilities/purchases/{identifier}/recovery", status_code=201)
def propose_recovery(
    identifier: UUID, body: RecoveryProposal, request: Request,
    admin: Admin = Depends(finance_operator), db: Session = Depends(get_db),
    provider: PurchaseProvider | None = Depends(purchase_provider),
):
    row, start = unresolved_intent(db, identifier)
    confirm_candidate(provider, row, body.provider_reference, start)
    audit = create_admin_audit_log(
        db, admin, "utility_recovery_proposed", "utility_purchase", str(identifier), request=request,
        extra_data=body.model_dump(),
    )
    proposal = audit.id
    db.commit()
    return {"proposal": proposal, "state": "pending_independent_review"}


@router.post("/admin/utilities/purchases/{identifier}/recovery/{proposal}/approve")
def approve_recovery(
    identifier: UUID, proposal: UUID, request: Request,
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
    provider: PurchaseProvider | None = Depends(purchase_provider),
):
    row, start = unresolved_intent(db, identifier)
    audit = db.get(AdminAuditLog, proposal)
    if audit is None or audit.action != "utility_recovery_proposed" or audit.resource_id != str(identifier):
        raise HTTPException(404, "Recovery proposal not found.")
    if audit.admin_id == admin.id:
        raise HTTPException(403, "A different administrator must approve recovery.")
    submitted = RecoveryProposal.model_validate(audit.extra_data)
    confirm_candidate(provider, row, submitted.provider_reference, start)
    row.provider_id = submitted.provider_reference
    row.state = "pending"
    try:
        create_admin_audit_log(
            db, admin, "utility_recovery_approved", "utility_purchase", str(identifier), request=request,
            extra_data={"proposal": str(proposal), **submitted.model_dump()},
        )
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Provider reference is already bound to a purchase.") from exc
    return {"reference": identifier, "status": "pending"}
