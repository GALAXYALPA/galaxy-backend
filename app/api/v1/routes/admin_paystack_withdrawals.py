from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.admin import require_super_admin
from app.auth.ngn import ngn_approval
from app.bytid import lock_user
from app.database.database import get_db
from app.models.admin import Admin
from app.models.paystack_withdrawal import PaystackBeneficiary, PaystackWithdrawal
from app.paystack.beneficiaries import approve_beneficiary, beneficiary_summary, get_beneficiary
from app.paystack.withdrawals import dispatch, reconcile, summary
from app.services.admin_audit import create_admin_audit_log


router = APIRouter(prefix="/admin/paystack", tags=["Admin Paystack Withdrawals"])


class OwnershipReview(BaseModel):
    confirmed_account_name: str = Field(min_length=1, max_length=180)
    evidence_reference: str = Field(pattern=r"^[A-Za-z0-9._:/-]{5,100}$")


class OperatorReason(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


@router.get("/beneficiaries")
def review_beneficiaries(
    user_id: UUID, offset: int = Query(0, ge=0),
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    rows = db.scalars(select(PaystackBeneficiary).where(
        PaystackBeneficiary.user_id == user_id,
    ).order_by(PaystackBeneficiary.created_at.desc(), PaystackBeneficiary.id).offset(offset).limit(100))
    approval = ngn_approval(db, user_id)
    return [{**beneficiary_summary(row, approval), "user_id": row.user_id,
             "kyc_attempt_id": row.kyc_attempt_id, "ngn_approval_id": row.ngn_approval_id,
             "account_number": row.account_number} for row in rows]


@router.post("/beneficiaries/{identifier}/approve")
def approve(
    identifier: UUID, payload: OwnershipReview, request: Request,
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    row = get_beneficiary(db, identifier)
    approve_beneficiary(db, row, payload.confirmed_account_name.strip())
    try:
        create_admin_audit_log(
            db, admin, "confirm_ownership", "paystack_beneficiary", str(identifier), request=request,
            extra_data={"ngn_approval_id": str(row.ngn_approval_id), "evidence_reference": payload.evidence_reference},
        )
        result = beneficiary_summary(row, row.ngn_approval_id)
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "Paystack recipient is already mapped.") from None
    return result


@router.post("/beneficiaries/{identifier}/revoke")
def revoke(
    identifier: UUID, payload: OperatorReason, request: Request,
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    row = get_beneficiary(db, identifier)
    lock_user(db, row.user_id)
    row = get_beneficiary(db, identifier)
    row.ngn_approval_id = None
    row.ownership_review_status = "revoked"
    create_admin_audit_log(db, admin, "revoke_ownership", "paystack_beneficiary", str(identifier),
                           description=payload.reason, request=request)
    result = beneficiary_summary(row, None)
    db.commit()
    return result


@router.get("/withdrawals")
def review_withdrawals(
    offset: int = Query(0, ge=0), admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    rows = db.scalars(select(PaystackWithdrawal).order_by(
        PaystackWithdrawal.created_at.desc(), PaystackWithdrawal.reference,
    ).offset(offset).limit(100))
    return [{**summary(row), "user_id": row.user_id, "provider_status": row.provider_status,
             "transfer_code": row.transfer_code, "checked_at": row.checked_at} for row in rows]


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
    payload: OperatorReason, request: Request, reference: str = Path(min_length=1, max_length=100),
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    row, confirmed = reconcile(db, reference)
    if row is None:
        raise HTTPException(404, "Withdrawal not found.")
    if confirmed or row.status != "unknown" or row.provider_id is not None:
        db.commit()
        raise HTTPException(409, "Only a missing provider reference with an uncertain submission can be retried.")
    create_admin_audit_log(db, admin, "retry_same_reference", "paystack_withdrawal", reference,
                          description=payload.reason, request=request)
    row = dispatch(db, reference, retry=True)
    result = summary(row)
    db.commit()
    return result
