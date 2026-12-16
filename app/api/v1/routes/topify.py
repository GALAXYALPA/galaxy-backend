"""Authenticated Topify receipt inbox. Records are quarantined pending merchant reconciliation."""
import hashlib
import json

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.admin import require_super_admin
from app.core.config import settings
from app.database.database import get_db
from app.services.topify import IDENTIFIER, TopifyClient, valid_signature

router = APIRouter(tags=["Topify"])


@router.post("/webhooks/topify")
async def receive(request: Request, signature: str | None = Header(None, alias="X-Topify-Signature"),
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
    if event == "charge.success":
        reference = data.get("reference")
        amount, fee = data.get("amount"), data.get("fee")
        if (not isinstance(reference, str) or not IDENTIFIER.fullmatch(reference)
                or type(amount) is not int or type(fee) is not int or not 0 <= fee < amount <= 10**15
                or data.get("currency") != "NGN" or data.get("status") != "success"):
            raise HTTPException(422, "Invalid Topify charge.")
        db.execute(text("""
            INSERT INTO topify_events(fingerprint, reference, amount_kobo, fee_kobo)
            VALUES (:digest,:reference,:amount,:fee) ON CONFLICT DO NOTHING
        """), {"digest": hashlib.sha256(body).hexdigest(), "reference": reference,
               "amount": amount, "fee": fee})
        db.commit()
    return {"received": True}


@router.get("/admin/payments/topify/events")
def events(admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    rows = db.execute(text("""
        SELECT reference,amount_kobo,fee_kobo,received_at FROM topify_events
        ORDER BY received_at DESC,fingerprint LIMIT 100
    """)).mappings()
    return [dict(row) for row in rows]


@router.get("/admin/payments/topify/events/{reference}/verify")
def verify_event(reference: str, admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    if not IDENTIFIER.fullmatch(reference):
        raise HTTPException(404, "Topify event not found.")
    records = db.execute(text("""
        SELECT DISTINCT amount_kobo,fee_kobo FROM topify_events WHERE reference=:reference
    """), {"reference": reference}).all()
    if not records:
        raise HTTPException(404, "Topify event not found.")
    result = TopifyClient().verify(reference)
    matched = (len(records) == 1 and isinstance(result, dict) and result.get("reference") == reference
               and type(result.get("amount")) is int and type(result.get("fee")) is int
               and (result["amount"], result["fee"]) == tuple(records[0]) and result.get("status") == "success")
    return {"reference": reference, "amount_and_fee_match": matched, "status": "awaiting_settlement_review"}
