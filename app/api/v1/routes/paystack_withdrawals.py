from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr, StrictInt
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.bytid import lock_user
from app.auth.ngn import ngn_approval, require_ngn_wallet_eligible
from app.database.database import get_db
from app.models.paystack_withdrawal import PaystackBeneficiary, PaystackWithdrawal
from app.models.admin_audit_log import AdminAuditLog
from app.models.user import User
from app.paystack.banks import directory, resolve
from app.paystack.beneficiaries import beneficiary_summary, save_beneficiary
from app.paystack.withdrawals import dispatch, reconcile, reserve, summary, withdrawal_quote


router = APIRouter(prefix="/paystack", tags=["Paystack Withdrawals"])


class BankAccount(BaseModel):
    model_config = ConfigDict(extra="forbid")

    bank_code: str = Field(pattern=r"^[0-9]{3,12}$")
    account_number: str = Field(pattern=r"^[0-9]{10}$")


class WithdrawalQuoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    beneficiary_id: UUID
    amount_kobo: StrictInt = Field(gt=0, le=10**15)


class WithdrawalRequest(WithdrawalQuoteRequest):
    transaction_pin: SecretStr = Field(min_length=4, max_length=4)
    quote_token: SecretStr | None = Field(default=None, max_length=4096)


@router.get("/banks")
def list_banks(
    user: User = Depends(get_current_user),
    q: str = Query("", max_length=100),
):
    banks, stale = directory()
    term = q.strip().casefold()
    return {"banks": [{"code": bank.code, "name": bank.name} for bank in banks
                      if term in bank.name.casefold() or term in bank.code], "stale": stale}


@router.post("/validate-bank-account")
def validate_account(
    payload: BankAccount, response: Response,
    user: User = Depends(get_current_user),
):
    bank, name = resolve(payload.bank_code, payload.account_number)
    response.headers["Cache-Control"] = "no-store"
    return {"bank_code": bank.code, "bank_name": bank.name, "account_name": name,
            "account_number": payload.account_number, "ownership_verified": False}


@router.post("/beneficiaries")
def add_beneficiary(
    payload: BankAccount, response: Response,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    if not lock_user(db, user.id):
        raise HTTPException(403, "Account is inactive.")
    row = save_beneficiary(db, user.id, payload.bank_code, payload.account_number)
    result = beneficiary_summary(row, ngn_approval(db, user.id))
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/beneficiaries")
def list_beneficiaries(
    response: Response, offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    approval = ngn_approval(db, user.id)
    rows = db.scalars(select(PaystackBeneficiary).where(
        PaystackBeneficiary.user_id == user.id,
    ).order_by(PaystackBeneficiary.created_at.desc(), PaystackBeneficiary.id).offset(offset).limit(100))
    response.headers["Cache-Control"] = "no-store"
    result = []
    for row in rows:
        item = beneficiary_summary(row, approval)
        if item["status"] in {"rejected", "revoked"}:
            item["review_reason"] = db.scalar(select(AdminAuditLog.description).where(
                AdminAuditLog.resource_type == "paystack_beneficiary",
                AdminAuditLog.resource_id == str(row.id),
                AdminAuditLog.action.in_(("reject_ownership", "revoke_ownership")),
            ).order_by(AdminAuditLog.created_at.desc(), AdminAuditLog.id.desc()).limit(1))
        result.append(item)
    return result


@router.post("/withdraw/quote")
def quote_withdrawal(
    payload: WithdrawalQuoteRequest, response: Response,
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    return withdrawal_quote(db, user, payload.beneficiary_id, payload.amount_kobo)


@router.post("/withdraw", status_code=202)
def create_withdrawal(
    payload: WithdrawalRequest, response: Response,
    key: str = Header(alias="Idempotency-Key", min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$"),
    user: User = Depends(require_ngn_wallet_eligible), db: Session = Depends(get_db),
):
    pin = payload.transaction_pin.get_secret_value()
    if not pin.isascii() or not pin.isdecimal():
        raise HTTPException(422, "Transaction PIN must contain four ASCII digits.")
    token = payload.quote_token.get_secret_value() if payload.quote_token else None
    row = reserve(db, user, key, payload.beneficiary_id, payload.amount_kobo, pin, token)
    reference = row.reference
    db.commit()

    try:
        if row.status == "queued":
            dispatch(db, reference)
        row = db.get(PaystackWithdrawal, reference, populate_existing=True)
        # A queued row means preflight declined to dispatch it. Do not turn that
        # known local no-send into an unnecessary provider 404 reconciliation.
        if row.status != "queued":
            row, _ = reconcile(db, reference)
        db.commit()
    except HTTPException:
        db.rollback()
        row = db.get(PaystackWithdrawal, reference)
    response.headers["Cache-Control"] = "no-store"
    return summary(row, db.get(PaystackBeneficiary, row.beneficiary_id))


@router.get("/withdrawals")
def list_withdrawals(
    response: Response, offset: int = Query(0, ge=0),
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    rows = db.scalars(select(PaystackWithdrawal).where(
        PaystackWithdrawal.user_id == user.id,
    ).order_by(PaystackWithdrawal.created_at.desc(), PaystackWithdrawal.reference).offset(offset).limit(100))
    return [summary(row, db.get(PaystackBeneficiary, row.beneficiary_id)) for row in rows]


@router.get("/withdrawals/{reference}")
def get_withdrawal(
    response: Response, reference: str = Path(min_length=1, max_length=100),
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    row = db.get(PaystackWithdrawal, reference)
    if row is None or row.user_id != user.id:
        raise HTTPException(404, "Withdrawal not found.")
    response.headers["Cache-Control"] = "no-store"
    return summary(row, db.get(PaystackBeneficiary, row.beneficiary_id))
