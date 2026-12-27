import csv
import io
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import AwareDatetime, BaseModel, Field
from sqlalchemy import String, cast, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.admin import get_current_admin, require_super_admin
from app.auth.ngn import ngn_approval
from app.bytid import lock_user
from app.database.database import get_db
from app.models.admin import Admin
from app.models.paystack_withdrawal import PaystackBeneficiary, PaystackWithdrawal
from app.models.transaction import Transaction
from app.models.user import User
from app.paystack.beneficiaries import approve_beneficiary, beneficiary_summary, get_beneficiary
from app.paystack.withdrawals import dispatch, paystack_ngn_balance_kobo, reconcile, summary
from app.services.admin_audit import create_admin_audit_log
from app.wallet.service import WalletService
from app.core.config import settings


router = APIRouter(prefix="/admin/paystack", tags=["Admin Paystack Withdrawals"])


class OwnershipReview(BaseModel):
    confirmed_account_name: str = Field(min_length=1, max_length=180)
    evidence_reference: str = Field(pattern=r"^[A-Za-z0-9._:/-]{5,100}$")


class OperatorReason(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


class ProviderRecoveryEvidence(OperatorReason):
    provider_evidence_reference: str = Field(pattern=r"^[A-Za-z0-9._:/-]{5,120}$")


def beneficiary_review_summary(row: PaystackBeneficiary, approval_id: UUID | None) -> dict:
    """Return the admin review fields without exposing a full bank account number."""
    return {
        **beneficiary_summary(row, approval_id),
        "user_id": row.user_id,
        "kyc_attempt_id": row.kyc_attempt_id,
        "ngn_approval_id": row.ngn_approval_id,
    }


def finance_viewer(admin: Admin = Depends(get_current_admin)) -> Admin:
    if admin.role not in {"finance_operator", "super_admin"}:
        raise HTTPException(403, "Finance access required.")
    return admin


def withdrawal_report_query(
    *, user_id: UUID | None, reference: str | None, status: str | None,
    start: datetime | None, end: datetime | None,
    minimum_amount_kobo: int | None, maximum_amount_kobo: int | None,
):
    if start and end and start >= end:
        raise HTTPException(422, "Report start must precede end.")
    if minimum_amount_kobo is not None and maximum_amount_kobo is not None and minimum_amount_kobo > maximum_amount_kobo:
        raise HTTPException(422, "Minimum amount must not exceed maximum amount.")
    query = select(PaystackWithdrawal)
    if user_id is not None:
        query = query.where(PaystackWithdrawal.user_id == user_id)
    if reference:
        query = query.where(PaystackWithdrawal.reference.ilike(reference.strip() + "%"))
    if status:
        query = query.where(PaystackWithdrawal.status == status)
    if start:
        query = query.where(PaystackWithdrawal.created_at >= start)
    if end:
        query = query.where(PaystackWithdrawal.created_at < end)
    if minimum_amount_kobo is not None:
        query = query.where(PaystackWithdrawal.amount_kobo >= minimum_amount_kobo)
    if maximum_amount_kobo is not None:
        query = query.where(PaystackWithdrawal.amount_kobo <= maximum_amount_kobo)
    return query.order_by(PaystackWithdrawal.created_at.desc(), PaystackWithdrawal.reference)


@router.get("/beneficiaries")
def review_beneficiaries(
    response: Response,
    user_id: UUID | None = None, status: str | None = Query(None, pattern=r"^(pending_review|verified|rejected|revoked)$"),
    search: str | None = Query(None, min_length=2, max_length=120),
    offset: int = Query(0, ge=0),
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    query = select(PaystackBeneficiary)
    if user_id is not None:
        query = query.where(PaystackBeneficiary.user_id == user_id)
    if status is not None:
        query = query.where(PaystackBeneficiary.ownership_review_status == status)
    if search is not None:
        needle = search.strip()
        if needle:
            terms = [
                PaystackBeneficiary.account_name.ilike(f"%{needle}%"),
                PaystackBeneficiary.bank_name.ilike(f"%{needle}%"),
                cast(PaystackBeneficiary.user_id, String) == needle,
                User.email.ilike(f"%{needle}%"),
                User.phone.ilike(f"%{needle}%"),
                User.first_name.ilike(f"%{needle}%"),
                User.last_name.ilike(f"%{needle}%"),
            ]
            digits = "".join(character for character in needle if character.isdigit())
            if len(digits) >= 4:
                terms.append(PaystackBeneficiary.account_number.like(f"%{digits[-4:]}"))
            query = query.join(User, User.id == PaystackBeneficiary.user_id).where(or_(*terms))
    rows = db.scalars(query.order_by(PaystackBeneficiary.created_at.desc(), PaystackBeneficiary.id).offset(offset).limit(100))
    result = []
    for row in rows:
        approval = ngn_approval(db, row.user_id)
        result.append(beneficiary_review_summary(row, approval))
    return result


@router.get("/beneficiaries/counts")
def beneficiary_review_counts(
    response: Response,
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    rows = db.execute(
        select(PaystackBeneficiary.ownership_review_status, func.count())
        .group_by(PaystackBeneficiary.ownership_review_status)
    ).all()
    counts = {"pending_review": 0, "verified": 0, "rejected": 0, "revoked": 0}
    for status, count in rows:
        if status in counts:
            counts[status] = count
    return counts


def notify_beneficiary_customer(db: Session, row: PaystackBeneficiary, audit_id: UUID, *, title: str, message: str) -> None:
    db.execute(text("""INSERT INTO customer_notifications
        (user_id,event_key,category,title,message,target_kind,target_id)
        VALUES (:user_id,:event_key,'withdrawal',:title,:message,'bank_beneficiary',:target_id)
        ON CONFLICT (user_id,event_key) DO NOTHING"""), {
        "user_id": row.user_id, "event_key": f"beneficiary-review:{audit_id}",
        "title": title, "message": message[:1200], "target_id": row.id,
    })


@router.post("/beneficiaries/{identifier}/approve")
def approve(
    identifier: UUID, payload: OwnershipReview, request: Request,
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    row = get_beneficiary(db, identifier)
    approve_beneficiary(db, row, payload.confirmed_account_name.strip())
    try:
        audit = create_admin_audit_log(
            db, admin, "confirm_ownership", "paystack_beneficiary", str(identifier), request=request,
            extra_data={"ngn_approval_id": str(row.ngn_approval_id), "evidence_reference": payload.evidence_reference},
        )
        notify_beneficiary_customer(db, row, audit.id, title="Bank beneficiary approved",
                                    message=f"Your {row.bank_name} account ending {row.account_number[-4:]} was approved for withdrawals.")
        result = beneficiary_summary(row, row.ngn_approval_id)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Paystack recipient is already mapped.") from None
    return result


@router.post("/beneficiaries/{identifier}/reject")
def reject(
    identifier: UUID, payload: OperatorReason, request: Request,
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    row = get_beneficiary(db, identifier)
    if not lock_user(db, row.user_id):
        raise HTTPException(403, "Customer account is inactive.")
    row = get_beneficiary(db, identifier, lock=True)
    row.ngn_approval_id = None
    row.ownership_review_status = "rejected"
    audit = create_admin_audit_log(
        db, admin, "reject_ownership", "paystack_beneficiary", str(identifier),
        description=payload.reason.strip(), request=request,
    )
    notify_beneficiary_customer(
        db, row, audit.id, title="Bank beneficiary needs attention",
        message=f"Your {row.bank_name} account ending {row.account_number[-4:]} was not approved. Reason: {payload.reason.strip()}",
    )
    result = beneficiary_summary(row, None)
    db.commit()
    return result


@router.post("/beneficiaries/{identifier}/revoke")
def revoke(
    identifier: UUID, payload: OperatorReason, request: Request,
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    row = get_beneficiary(db, identifier)
    if not lock_user(db, row.user_id):
        raise HTTPException(403, "Customer account is inactive.")
    row = get_beneficiary(db, identifier, lock=True)
    row.ngn_approval_id = None
    row.ownership_review_status = "revoked"
    audit = create_admin_audit_log(db, admin, "revoke_ownership", "paystack_beneficiary", str(identifier),
                                   description=payload.reason.strip(), request=request)
    notify_beneficiary_customer(
        db, row, audit.id, title="Bank beneficiary approval revoked",
        message=f"Approval for your {row.bank_name} account ending {row.account_number[-4:]} was revoked. Reason: {payload.reason.strip()}",
    )
    result = beneficiary_summary(row, None)
    db.commit()
    return result


@router.get("/withdrawals")
def review_withdrawals(
    response: Response,
    offset: int = Query(0, ge=0), limit: int = Query(100, ge=1, le=100),
    user_id: UUID | None = None, reference: str | None = Query(None, min_length=1, max_length=100),
    status: str | None = Query(None, min_length=1, max_length=24),
    start: AwareDatetime | None = None, end: AwareDatetime | None = None,
    minimum_amount_kobo: int | None = Query(None, ge=0, le=10**15),
    maximum_amount_kobo: int | None = Query(None, ge=0, le=10**15),
    admin: Admin = Depends(finance_viewer), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    rows = db.scalars(withdrawal_report_query(
        user_id=user_id, reference=reference, status=status, start=start, end=end,
        minimum_amount_kobo=minimum_amount_kobo, maximum_amount_kobo=maximum_amount_kobo,
    ).offset(offset).limit(limit))
    return [{**summary(row), "user_id": row.user_id, "provider_status": row.provider_status,
             "provider_id": row.provider_id, "transfer_code": row.transfer_code,
             "reconciliation_attempts": row.reconciliation_attempts,
             "checked_at": row.checked_at} for row in rows]


@router.get("/withdrawals/liquidity")
def withdrawal_liquidity(
    response: Response, admin: Admin = Depends(finance_viewer), db: Session = Depends(get_db),
):
    """Admin-only live Paystack liquidity and local reservation summary."""
    response.headers["Cache-Control"] = "no-store"
    reserve_fee = settings.PAYSTACK_WITHDRAWAL_PROVIDER_RESERVE_KOBO
    try:
        balance = paystack_ngn_balance_kobo()
    except HTTPException:
        return {"status": "unavailable", "provider": "paystack", "currency": "NGN",
                "withdrawals_enabled": False, "provider_reserve_fee_kobo": reserve_fee}
    pending = db.scalars(select(PaystackWithdrawal.amount_kobo).where(
        PaystackWithdrawal.status.in_(("queued", "unknown", "provider_review")),
    )).all()
    reserved = sum(int(value) + (reserve_fee or 0) for value in pending)
    minimum = settings.PAYSTACK_WITHDRAWAL_MIN_KOBO or 0
    threshold = minimum + (reserve_fee or 0)
    enabled = bool(settings.PAYSTACK_WITHDRAWALS_ENABLED and reserve_fee is not None)
    status = "disabled" if not enabled else "low" if balance - reserved < threshold else "available"
    return {"status": status, "provider": "paystack", "currency": "NGN", "available_balance_kobo": balance,
            "reserved_outflow_kobo": reserved, "provider_reserve_fee_kobo": reserve_fee,
            "minimum_dispatch_liquidity_kobo": threshold, "withdrawals_enabled": enabled}


@router.get("/withdrawals/export.csv")
def export_withdrawals(
    user_id: UUID | None = None, reference: str | None = Query(None, min_length=1, max_length=100),
    status: str | None = Query(None, min_length=1, max_length=24),
    start: AwareDatetime | None = None, end: AwareDatetime | None = None,
    minimum_amount_kobo: int | None = Query(None, ge=0, le=10**15),
    maximum_amount_kobo: int | None = Query(None, ge=0, le=10**15),
    admin: Admin = Depends(finance_viewer), db: Session = Depends(get_db),
):
    rows = list(db.scalars(withdrawal_report_query(
        user_id=user_id, reference=reference, status=status, start=start, end=end,
        minimum_amount_kobo=minimum_amount_kobo, maximum_amount_kobo=maximum_amount_kobo,
    ).limit(10_001)))
    if len(rows) > 10_000:
        raise HTTPException(422, "Narrow the filters to export no more than 10,000 withdrawal records.")
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(("reference", "customer_id", "beneficiary_id", "amount_kobo", "fee_kobo",
                     "total_debit_kobo", "status", "provider_status", "provider_transfer_id",
                     "transfer_code", "created_at", "last_checked_at"))
    for row in rows:
        writer.writerow((row.reference, row.user_id, row.beneficiary_id, row.amount_kobo, row.fee_kobo,
                         row.amount_kobo + row.fee_kobo, row.status, row.provider_status or "",
                         row.provider_id or "", row.transfer_code or "", row.created_at.isoformat(),
                         row.checked_at.isoformat() if row.checked_at else ""))
    return Response(
        content=output.getvalue(), media_type="text/csv",
        headers={
            "Content-Disposition": 'attachment; filename="customer-withdrawals.csv"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/withdrawals/{reference}/reconcile")
def reconcile_one(
    request: Request, reference: str = Path(min_length=1, max_length=100),
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    row, confirmed = reconcile(db, reference)
    if row is None:
        raise HTTPException(404, "Withdrawal not found.")
    create_admin_audit_log(db, admin, "reconcile", "paystack_withdrawal", reference, request=request,
                           extra_data={"provider_confirmed": confirmed})
    result = summary(row)
    db.commit()
    return result


@router.post("/withdrawals/{reference}/retry")
def retry_unknown(
    payload: ProviderRecoveryEvidence, request: Request, reference: str = Path(min_length=1, max_length=100),
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    row, confirmed = reconcile(db, reference)
    if row is None:
        raise HTTPException(404, "Withdrawal not found.")
    if confirmed or row.status not in ("unknown", "provider_review") or row.provider_id is not None:
        db.commit()
        raise HTTPException(409, "Only a missing provider reference with an uncertain submission can be retried.")
    create_admin_audit_log(db, admin, "retry_same_reference", "paystack_withdrawal", reference,
                          description=payload.reason, request=request,
                          extra_data={"provider_evidence_reference": payload.provider_evidence_reference})
    row = dispatch(db, reference, retry=True)
    result = summary(row)
    db.commit()
    return result


@router.post("/withdrawals/{reference}/recover-failed")
def recover_definitive_failure(
    payload: ProviderRecoveryEvidence, request: Request,
    reference: str = Path(min_length=1, max_length=100),
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    """Release a reserved withdrawal only when provider evidence is recorded by a super-admin."""
    row, confirmed = reconcile(db, reference)
    if row is None:
        raise HTTPException(404, "Withdrawal not found.")
    if confirmed or row.status not in ("unknown", "provider_review") or row.provider_id is not None:
        db.rollback()
        raise HTTPException(409, "The provider outcome is known or not eligible for evidence-based recovery.")
    row = db.get(PaystackWithdrawal, reference, populate_existing=True, with_for_update=True)
    if row.refund_id is not None:
        result = summary(row)
        db.commit()
        return result
    transaction = db.get(Transaction, row.transaction_id, populate_existing=True, with_for_update=True)
    if transaction is None or transaction.status not in ("pending", "failed"):
        db.rollback()
        raise HTTPException(409, "Withdrawal ledger state requires financial investigation.")
    transaction.status = "failed"
    row.status = "failed"
    row.provider_status = "not_accepted"
    refund = WalletService.refund_withdrawal(
        db, transaction=transaction, description="Provider-confirmed non-acceptance of Paystack withdrawal",
    )
    db.flush()
    row.refund_id = refund.id
    create_admin_audit_log(
        db, admin, "confirm_nonacceptance_and_refund", "paystack_withdrawal", reference,
        description=payload.reason.strip(), request=request,
        extra_data={"provider_evidence_reference": payload.provider_evidence_reference},
    )
    result = summary(row)
    db.commit()
    return result
