"""Authenticated Topify receipt inbox. Records are quarantined pending merchant reconciliation."""
import hashlib
import json

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.auth.admin import require_super_admin
from app.auth.dependencies import get_current_user
from app.core.config import settings
from app.database.database import get_db
from app.services.topify import IDENTIFIER, valid_signature
from app.models.topify import TopifyDeposit, TopifyVirtualAccount
from app.models.user import User
from app.services.topify_deposits import account_view, capture_verified_webhook, provision_accounts, reconcile_one
from app.services.admin_audit import create_admin_audit_log

router = APIRouter(tags=["Topify"])


@router.post("/webhooks/topify")
async def receive(request: Request, signature: str | None = Header(None, alias="X-Topify-Signature"),
                  event_header: str | None = Header(None, alias="X-Topify-Event"),
                  delivery: str | None = Header(None, alias="X-Topify-Delivery"),
                  db: Session = Depends(get_db)):
    if not settings.TOPIFY_SANDBOX_ENABLED:
        raise HTTPException(503, "Topify sandbox is unavailable.")
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 256_000:
            raise HTTPException(413, "Topify event is too large.")
    if not valid_signature(body, signature):
        raise HTTPException(401, "Invalid Topify signature.")
    try:
        payload = json.loads(body)
        event = payload["event"]
        data = payload["data"]
        if not isinstance(event, str) or not isinstance(data, dict):
            raise ValueError
    except (ValueError, KeyError, TypeError, RecursionError):
        raise HTTPException(400, "Invalid Topify webhook.") from None
    if event_header is not None and event_header != event:
        raise HTTPException(400, "Topify event header mismatch.")
    if delivery is not None and (not IDENTIFIER.fullmatch(delivery) or len(delivery) > 120):
        raise HTTPException(400, "Invalid Topify delivery identifier.")
    if event == "charge.success":
        reference = data.get("reference")
        amount, fee = data.get("amount"), data.get("fee")
        if (not isinstance(reference, str) or not IDENTIFIER.fullmatch(reference)
                or type(amount) is not int or type(fee) is not int or not 0 <= fee < amount <= 10**15
                or data.get("currency") != "NGN" or data.get("status") != "success"):
            raise HTTPException(422, "Invalid Topify charge.")
        fingerprint = hashlib.sha256(body).hexdigest()
        db.execute(text("""
            INSERT INTO topify_events(fingerprint, reference, amount_kobo, fee_kobo)
            VALUES (:digest,:reference,:amount,:fee) ON CONFLICT DO NOTHING
        """), {"digest": fingerprint, "reference": reference,
               "amount": amount, "fee": fee})
        capture_verified_webhook(db, fingerprint=fingerprint, data=data)
        db.commit()
    return {"received": True}


@router.post("/payments/topify/virtual-account/provision", status_code=201)
def provision(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = provision_accounts(db, user)
    db.commit()
    return [account_view(row) for row in rows]


@router.get("/payments/topify/virtual-accounts")
def customer_accounts(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(TopifyVirtualAccount).where(TopifyVirtualAccount.user_id == user.id)
                      .order_by(TopifyVirtualAccount.created_at)).all()
    return [account_view(row) for row in rows]


@router.get("/payments/topify/deposits")
def customer_deposits(user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.scalars(select(TopifyDeposit).where(TopifyDeposit.user_id == user.id)
                      .order_by(TopifyDeposit.created_at.desc()).limit(100)).all()
    return [{"reference": row.reference, "amount_kobo": row.amount_kobo,
             "fee_kobo": row.fee_kobo, "net_kobo": row.amount_kobo - row.fee_kobo,
             "status": row.status, "created_at": row.created_at} for row in rows]


@router.get("/admin/payments/topify/events")
def events(admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    rows = db.execute(text("""
        SELECT reference,amount_kobo,fee_kobo,received_at FROM topify_events
        ORDER BY received_at DESC,fingerprint LIMIT 100
    """)).mappings()
    return [dict(row) for row in rows]


@router.post("/admin/payments/topify/events/{reference}/verify")
def verify_event(reference: str, request: Request, admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    if not IDENTIFIER.fullmatch(reference):
        raise HTTPException(404, "Topify event not found.")
    if not db.scalar(text("SELECT 1 FROM topify_events WHERE reference=:reference LIMIT 1"), {"reference": reference}):
        raise HTTPException(404, "Topify event not found.")
    row = reconcile_one(db, reference)
    create_admin_audit_log(db, admin, "reconcile", "topify_deposit", reference,
                           request=request, extra_data={"result": row.status if row else "not_found",
                                                       "credited": bool(row and row.transaction_id)})
    db.commit()
    return {"reference": reference, "status": row.status if row else "not_found",
            "credited": bool(row and row.transaction_id)}


@router.get("/admin/payments/topify/deposits")
def admin_deposits(admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    rows = db.scalars(select(TopifyDeposit).order_by(TopifyDeposit.created_at.desc()).limit(100)).all()
    return [{"reference": row.reference, "customer_id": str(row.user_id) if row.user_id else None,
             "amount_kobo": row.amount_kobo, "fee_kobo": row.fee_kobo,
             "status": row.status, "attempts": row.attempts, "created_at": row.created_at} for row in rows]
