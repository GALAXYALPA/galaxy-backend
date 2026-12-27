import json
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, Field, StrictInt
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.auth.ngn import require_ngn_wallet_eligible
from app.core.config import settings
from app.database.database import get_db
from app.models.paystack import PaystackCustomer, PaystackDeposit, PaystackVirtualAccount
from app.models.user import User
from app.paystack.client import enabled, mode, valid_signature
from app.paystack.customers import DVA_CONSENT_VERSION, assign_account, customer_record, reconcile_account
from app.paystack.deposits import finalize, initialize, summary
from app.paystack.reconciliation import EVENTS, persist_event


router = APIRouter(prefix="/paystack", tags=["Paystack"])


class InitializeRequest(BaseModel):
    amount_kobo: StrictInt = Field(gt=0, le=10**15)
    channels: list[Literal["card", "bank", "ussd", "bank_transfer"]] = Field(
        default_factory=lambda: ["card", "bank_transfer"], min_length=1, max_length=4,
    )


class DedicatedAccountConsent(BaseModel):
    consent_version: Literal["paystack-dva-v1"]


@router.post("/customer")
def create_customer(
    user: User = Depends(require_ngn_wallet_eligible), db: Session = Depends(get_db),
):
    row = customer_record(db, user)
    result = {"customer_code": row.code, "mode": row.mode}
    db.commit()
    return result


def account_summary(row) -> dict:
    return {
        "status": row.status if row else "consent_required",
        "consent_required": not bool(
            row and (row.status == "active" or row.consent_version == DVA_CONSENT_VERSION)
        ),
        "consented_at": row.consented_at if row else None,
        "last_reconciled_at": row.last_reconciled_at if row else None,
        "account_number": row.number if row and row.status == "active" else None,
        "bank_name": row.bank_name if row and row.status == "active" else None,
        "account_name": row.account_name if row and row.status == "active" else None,
    }


@router.post("/virtual-account")
def create_virtual_account(
    payload: DedicatedAccountConsent, response: Response,
    user: User = Depends(require_ngn_wallet_eligible), db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    result = account_summary(assign_account(db, user, consent_version=payload.consent_version))
    db.commit()
    return result


@router.get("/virtual-account")
def get_virtual_account(
    response: Response, user: User = Depends(require_ngn_wallet_eligible), db: Session = Depends(get_db),
):
    current = enabled()
    if not settings.PAYSTACK_DVA_ENABLED:
        raise HTTPException(503, "Virtual accounts are unavailable. Use hosted checkout.")
    customer = db.get(PaystackCustomer, (user.id, current))
    account = db.get(PaystackVirtualAccount, (user.id, current))
    if customer:
        account = reconcile_account(db, customer) or account
    if account is not None and account.consent_version == DVA_CONSENT_VERSION and account.dispatch_started_at is None:
        account = assign_account(db, user, consent_version=DVA_CONSENT_VERSION)
    result = account_summary(account)
    if result["status"] == "not_started":
        job = db.scalar(text("""
            SELECT status FROM paystack_account_jobs WHERE user_id=:user AND mode=:mode
        """), {"user": user.id, "mode": current})
        if job in {"queued", "pending"}:
            result["status"] = "pending"
        elif job in {"failed", "review_required"}:
            result["status"] = "failed"
    response.headers["Cache-Control"] = "no-store"
    db.commit()
    return result


@router.post("/deposit/initialize")
def initialize_deposit(
    payload: InitializeRequest, response: Response,
    key: str = Header(alias="Idempotency-Key", min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$"),
    user: User = Depends(require_ngn_wallet_eligible), db: Session = Depends(get_db),
):
    if len(set(payload.channels)) != len(payload.channels):
        raise HTTPException(422, "Payment channels must be unique.")
    row = initialize(db, user, key, payload.amount_kobo, payload.channels)
    result = summary(row, checkout=True)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


@router.get("/deposit/verify/{reference}")
def verify_deposit(
    response: Response, reference: str = Path(min_length=1, max_length=100),
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    row = finalize(db, reference, owner=user.id)
    result = summary(row)
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post("/deposit/{reference}/release")
def release_held_deposit(
    reference: str = Path(min_length=1, max_length=100),
    user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    row = finalize(db, reference, owner=user.id, release=True)
    result = summary(row)
    db.commit()
    return result


@router.get("/deposits")
def list_deposits(
    offset: int = Query(0, ge=0), user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    return [summary(row) for row in db.scalars(select(PaystackDeposit).where(
        PaystackDeposit.user_id == user.id,
    ).order_by(PaystackDeposit.created_at.desc(), PaystackDeposit.reference.desc()).offset(offset).limit(100))]


async def signed_payload(
    request: Request,
    legacy: str | None = Header(default=None, alias="X-Paystack-Signature"),
    signed: str | None = Header(default=None, alias="Paystack-Signature"),
) -> dict:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 256_000:
            raise HTTPException(413, "Paystack event is too large.")
    if not valid_signature(bytes(body), legacy, signed):
        raise HTTPException(401, "Invalid Paystack webhook signature.")
    try:
        event = json.loads(body)
        if isinstance(event, dict) and isinstance(event.get("event"), str) and isinstance(event.get("data"), dict):
            return event
    except (ValueError, RecursionError):
        pass
    raise HTTPException(400, "Invalid Paystack event.")


@router.post("/webhook")
def webhook(event: dict = Depends(signed_payload), db: Session = Depends(get_db)):
    current = mode()
    kind = event["event"]
    data = event["data"]
    if kind in EVENTS:
        if data.get("domain") not in (None, current):
            raise HTTPException(400, "Paystack event mode mismatch.")
        persist_event(db, current, kind, data)
        db.commit()
    return {"received": True}


webhook_router = APIRouter(tags=["Payment webhooks"])
webhook_router.add_api_route("/webhooks/paystack", webhook, methods=["POST"])
