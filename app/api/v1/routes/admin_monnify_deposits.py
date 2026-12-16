from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.admin import require_super_admin
from app.database.database import get_db
from app.models.admin import Admin
from app.models.monnify_account import MonnifyAccount
from app.models.monnify_deposit import MonnifyDeposit
from app.monnify.deposits import (
    check_deposit_mapping, deposit_summary, lock_deposit, read_payment, record_payment, release_deposit, verified_payment,
)
from app.services.admin_audit import create_admin_audit_log


router = APIRouter(prefix="/admin/monnify/deposits", tags=["Admin Monnify"])


class DepositResolution(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


@router.get("")
def list_held_deposits(
    before: str | None = Query(default=None, max_length=100),
    db: Session = Depends(get_db),
    admin: Admin = Depends(require_super_admin),
):
    query = select(MonnifyDeposit).where(MonnifyDeposit.status == "held")
    if before is not None:
        query = query.where(MonnifyDeposit.reference < before)
    return [deposit_summary(deposit) for deposit in db.scalars(
        query.order_by(MonnifyDeposit.reference.desc()).limit(100)
    )]


@router.post("/{reference}/reconcile")
def reconcile_deposit(
    request: Request,
    reference: str = Path(min_length=1, max_length=100),
    db: Session = Depends(get_db),
    admin: Admin = Depends(require_super_admin),
):
    data = verified_payment(reference)
    if data.get("paymentStatus") in ("PAID", "OVERPAID"):
        deposit = record_payment(db, read_payment(data, 502))
    elif data.get("paymentStatus") == "REVERSED":
        deposit = lock_deposit(db, reference)
        if deposit is None or deposit.status == "released":
            raise HTTPException(409, "Reversal requires separate ledger review.")
        account = db.get(MonnifyAccount, deposit.account_id)
        if account is None:
            raise HTTPException(409, "Reserved account mapping is unavailable.")
        check_deposit_mapping(data, deposit, account)
        deposit.status = "reversed"
    else:
        raise HTTPException(409, "Provider payment is not confirmed.")
    create_admin_audit_log(db, admin, "reconcile", "monnify_deposit", reference, request=request)
    summary = deposit_summary(deposit)
    db.commit()
    return summary


@router.post("/{reference}/release")
def compliance_release(
    payload: DepositResolution,
    request: Request,
    reference: str = Path(min_length=1, max_length=100),
    db: Session = Depends(get_db),
    admin: Admin = Depends(require_super_admin),
):
    reason = payload.reason.strip()
    if len(reason) < 5:
        raise HTTPException(422, "A compliance reason is required.")
    existing = lock_deposit(db, reference)
    if existing is None:
        raise HTTPException(404, "Deposit not found.")
    if existing.status == "held":
        deposit = release_deposit(db, reference, compliance=True)
        create_admin_audit_log(
            db, admin, "resolve_" + deposit.status, "monnify_deposit", reference,
            description=reason, request=request,
        )
    summary = deposit_summary(existing)
    db.commit()
    return summary
