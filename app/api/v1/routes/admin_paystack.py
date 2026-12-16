from datetime import date
from decimal import Decimal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.auth.admin import require_super_admin
from app.database.database import get_db
from app.models.admin import Admin
from app.models.finance import FinanceJournal
from app.models.paystack import PaystackCustomer, PaystackDeposit, PaystackEvent, PaystackVirtualAccount
from app.models.user import User
from app.paystack.client import api, enabled
from app.paystack.customers import customer_record, reconcile_account
from app.paystack.deposits import finalize, ngn_wallet, summary, verify_data
from app.paystack.reconciliation import reconcile_batch
from app.services.admin_audit import create_admin_audit_log
from app.wallet.service import WalletService


router = APIRouter(prefix="/admin/paystack", tags=["Admin Paystack"])


class Reason(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


class FullRefund(Reason):
    refund_id: int = Field(strict=True, gt=0, lt=2**64)


def note(payload: Reason) -> str:
    value = payload.reason.strip()
    if len(value) < 5:
        raise HTTPException(422, "A compliance reason is required.")
    return value


@router.post("/reconcile")
def run_reconciliation(
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    return reconcile_batch(db)


@router.get("/review")
def review_queue(
    offset: int = Query(0, ge=0), admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    deposits = db.scalars(select(PaystackDeposit).where(
        or_(PaystackDeposit.review.is_(True), PaystackDeposit.status == "held"),
    ).order_by(PaystackDeposit.created_at, PaystackDeposit.reference).offset(offset).limit(100))
    events = db.scalars(select(PaystackEvent).where(
        PaystackEvent.processed.is_(False),
    ).order_by(PaystackEvent.created_at, PaystackEvent.id).offset(offset).limit(100))
    return {
        "deposits": [summary(row) for row in deposits],
        "events": [{"id": event.id, "reference": event.reference, "provider_id": str(event.provider_id) if event.provider_id is not None else None,
                    "kind": event.kind, "mode": event.mode, "attempts": event.attempts} for event in events],
    }


@router.get("/deposits")
def list_deposits(
    offset: int = Query(0, ge=0), admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    rows = db.scalars(select(PaystackDeposit).order_by(PaystackDeposit.created_at.desc(), PaystackDeposit.reference)
                      .offset(offset).limit(100))
    return [summary(row) for row in rows]


@router.post("/deposits/{reference}/reconcile")
def reconcile_deposit(
    request: Request, reference: str = Path(min_length=1, max_length=100),
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    row = finalize(db, reference)
    if row is None:
        raise HTTPException(404, "Paystack deposit not yet confirmed.")
    create_admin_audit_log(db, admin, "reconcile", "paystack_deposit", reference, request=request)
    result = summary(row)
    db.commit()
    return result


@router.post("/deposits/{reference}/release")
def compliance_release(
    payload: Reason, request: Request, reference: str = Path(min_length=1, max_length=100),
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    reason = note(payload)
    existing = db.get(PaystackDeposit, reference)
    if existing is None or existing.status not in ("held", "credited"):
        raise HTTPException(409, "Only a previously held deposit may be released.")
    row = finalize(db, reference, release=True, compliance=True)
    create_admin_audit_log(db, admin, "compliance_release", "paystack_deposit", reference,
                           description=reason, request=request, extra_data={"status": row.status})
    result = summary(row)
    db.commit()
    return result


@router.post("/deposits/{reference}/reverse")
def compensate_full_reversal(
    payload: FullRefund, request: Request, reference: str = Path(min_length=1, max_length=100),
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    reason = note(payload)
    if enabled() != "live":
        raise HTTPException(409, "Only live deposits can have wallet adjustments.")
    row = finalize(db, reference)
    if row is None or not row.review:
        if row is not None and row.adjustment_id:
            return summary(row)
        raise HTTPException(409, "Deposit is not under review.")
    # Only the authoritative 'reversed' result permits an automatic full adjustment.
    data = verify_data(reference)
    if not data or data.get("status") != "reversed":
        raise HTTPException(409, "Full reversal is not provider-confirmed.")
    refund = api("GET", f"/refund/{payload.refund_id}")
    if (
        not isinstance(refund, dict) or refund.get("transaction") != row.provider_id
        or refund.get("domain") != "live" or refund.get("currency") != "NGN"
        or refund.get("status") != "processed" or refund.get("amount") != row.amount_kobo
    ):
        raise HTTPException(409, "Paystack did not confirm a processed full NGN refund.")
    wallet = ngn_wallet(db, row.user_id, lock=True)
    if row.transaction_id is not None and wallet.balance < Decimal(row.amount_kobo).scaleb(-2):
        # Preserve the freeze even when an adjustment would make the balance negative.
        db.commit()
        raise HTTPException(409, "Insufficient available balance for the full refund adjustment.")
    if row.adjustment_id is None and row.transaction_id is not None:
        if db.get(FinanceJournal, f"paystack-deposit-{row.provider_id}") is not None:
            db.commit()
            raise HTTPException(409, "This deposit has a ledger posting and requires an independently reconciled reversal.")
        adjustment = WalletService.debit(
            db, wallet_id=wallet.id, amount=Decimal(row.amount_kobo).scaleb(-2),
            reference=f"PS-REV-{row.provider_id}", transaction_type="deposit_reversal",
            provider="paystack", provider_reference=reference, description="Paystack full reversal",
            compliance_adjustment=True,
        )
        db.flush()
        row.adjustment_id = adjustment.id
    row.review = False
    row.status = "reversed"
    create_admin_audit_log(db, admin, "full_reversal", "paystack_deposit", reference,
                           description=reason, request=request, extra_data={"refund_id": payload.refund_id})
    result = summary(row)
    db.commit()
    return result


@router.post("/customers/{user_id}/reconcile")
def reconcile_customer(
    user_id: UUID, request: Request,
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(404, "User not found.")
    customer = customer_record(db, user, reconcile=True)
    row = reconcile_account(db, customer)
    create_admin_audit_log(db, admin, "reconcile", "paystack_customer", str(user_id), request=request)
    result = {"customer_code": customer.code, "virtual_account_status": row.status if row else "not_started"}
    db.commit()
    return result


@router.post("/virtual-accounts/{user_id}/requery")
def requery_account(
    user_id: UUID, transfer_date: date, request: Request,
    admin: Admin = Depends(require_super_admin), db: Session = Depends(get_db),
):
    row = db.get(PaystackVirtualAccount, (user_id, enabled()))
    if row is None or not row.number or not row.bank_slug:
        raise HTTPException(404, "Mapped virtual account not found.")
    api("GET", "/dedicated_account/requery", params={
        "account_number": row.number, "provider_slug": row.bank_slug, "date": transfer_date.isoformat(),
    })
    create_admin_audit_log(db, admin, "requery", "paystack_virtual_account", str(user_id), request=request)
    db.commit()
    return {"status": "requery_requested"}
