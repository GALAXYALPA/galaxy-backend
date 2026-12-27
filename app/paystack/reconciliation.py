import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from app.bytid import lock_user
from app.models.paystack import PaystackCustomer, PaystackDeposit, PaystackEvent
from app.paystack.client import CUSTOMER_CODE, REFERENCE, enabled
from app.paystack.customers import provider_id, reconcile_account
from app.paystack.deposits import finalize, ngn_wallet
from app.paystack.withdrawals import TRANSFER_EVENTS, reconcile as reconcile_transfer, reconcile_withdrawals
from app.core.config import settings


ASSIGNMENT_EVENTS = {"dedicatedaccount.assign.success", "dedicatedaccount.assign.failed"}
RISK_EVENTS = {
    "charge.dispute.create", "charge.dispute.remind", "charge.dispute.resolve",
    "refund.pending", "refund.processing", "refund.processed", "refund.failed",
}
EVENTS = ASSIGNMENT_EVENTS | RISK_EVENTS | TRANSFER_EVENTS | {"charge.success"}


def persist_event(db: Session, current: str, kind: str, data: dict) -> None:
    customer = data.get("customer")
    customer = customer if isinstance(customer, dict) else {}
    reference = data.get("reference")
    identifier = provider_id(data.get("id")) if kind in TRANSFER_EVENTS or kind == "charge.success" else None
    if kind in RISK_EVENTS:
        payment = data.get("transaction")
        if isinstance(payment, dict):
            reference = payment.get("reference")
            identifier = provider_id(payment.get("id"))
        else:
            reference = data.get("transaction_reference")
            identifier = provider_id(payment) or provider_id(data.get("transaction_id"))
    if not isinstance(reference, str) or not REFERENCE.fullmatch(reference):
        reference = None
    customer_code = customer.get("customer_code") or data.get("customer_code")
    if not isinstance(customer_code, str) or not CUSTOMER_CODE.fullmatch(customer_code):
        customer_code = None
    customer_id = provider_id(customer.get("id")) or provider_id(data.get("customer_id"))
    # Canonicalize the signed event for retry dedupe, retaining only routing identifiers.
    fingerprint = hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    fingerprint = hashlib.sha256(f"{kind}:{fingerprint}".encode()).hexdigest()
    db.execute(insert(PaystackEvent).values(
        id=uuid4(), mode=current, fingerprint=fingerprint, kind=kind, reference=reference,
        provider_id=identifier, customer_id=customer_id, customer_code=customer_code,
    ).on_conflict_do_nothing(index_elements=[PaystackEvent.mode, PaystackEvent.fingerprint]))
    if current == "live" and kind in RISK_EVENTS and kind != "refund.failed":
        flag_risk(db, current, reference, identifier)


def flag_risk(db: Session, current: str, reference: str | None, identifier: int | None) -> bool:
    matches = []
    if reference:
        matches.append(PaystackDeposit.reference == reference)
    if identifier:
        matches.append(PaystackDeposit.provider_id == identifier)
    if not matches:
        return False
    rows = db.execute(select(PaystackDeposit.reference, PaystackDeposit.user_id).where(
        PaystackDeposit.mode == current, or_(*matches),
    )).all()
    if len(rows) != 1:
        return False
    matched_reference, user_id = rows[0]
    lock_user(db, user_id)
    row = db.get(PaystackDeposit, matched_reference, populate_existing=True, with_for_update=True)
    if identifier and row.provider_id not in (None, identifier):
        return False
    if reference and row.reference != reference:
        return False
    ngn_wallet(db, user_id, lock=True)
    if row.adjustment_id is None and row.status != "reversed":
        row.review = True
    return True


def process_event(db: Session, event: PaystackEvent) -> bool:
    if event.kind in TRANSFER_EVENTS:
        if event.mode == "test":
            return True
        if not event.reference:
            return False
        row, confirmed = reconcile_transfer(db, event.reference)
        return confirmed and row.status in ("completed", "failed", "reversed", "conflict")
    if event.kind == "charge.success":
        if not event.reference:
            return False
        row = finalize(db, event.reference, expected_id=event.provider_id)
        return row is not None and row.status not in ("pending",)
    if event.kind in ASSIGNMENT_EVENTS:
        query = select(PaystackCustomer).where(PaystackCustomer.mode == event.mode)
        if event.customer_id:
            query = query.where(PaystackCustomer.provider_id == event.customer_id)
        elif event.customer_code:
            query = query.where(PaystackCustomer.code == event.customer_code)
        else:
            return False
        customer = db.scalar(query)
        if customer is None or (event.customer_code and customer.code != event.customer_code):
            return False
        row = reconcile_account(db, customer, assignment_failed=event.kind.endswith(".failed"))
        return row is not None and row.status != "pending"
    if event.kind in RISK_EVENTS:
        if event.mode == "test" or event.kind == "refund.failed":
            return True
        # Freeze conservatively. Refunds/disputes can be partial and are never auto-debited.
        return flag_risk(db, event.mode, event.reference, event.provider_id)
    return True


def reconcile_batch(db: Session, limit: int = 20) -> dict:
    current = enabled()
    now = datetime.now(timezone.utc)
    stats = {"events_processed": 0, "events_deferred": 0, "deposits_checked": 0}
    # One event per transaction lets multiple workers share the inbox and limits lock duration.
    for _ in range(min(limit, settings.PAYSTACK_DEPOSIT_RECONCILE_BATCH)):
        event = db.scalar(select(PaystackEvent).where(
            PaystackEvent.mode == current, PaystackEvent.processed.is_(False), PaystackEvent.retry_at <= now,
        ).order_by(PaystackEvent.retry_at, PaystackEvent.id).limit(1).with_for_update(skip_locked=True))
        if event is None:
            db.rollback()
            break
        try:
            with db.begin_nested():
                event.processed = process_event(db, event)
        except HTTPException:
            event.processed = False
        event.attempts += 1
        event.retry_at = now + timedelta(seconds=min(3600, 15 * 2**min(event.attempts, 8)))
        stats["events_processed" if event.processed else "events_deferred"] += 1
        db.commit()

    references = db.scalars(select(PaystackDeposit.reference).where(
        PaystackDeposit.mode == current, PaystackDeposit.status.in_(("pending", "held")),
        or_(PaystackDeposit.checked_at.is_(None), PaystackDeposit.checked_at <= now - timedelta(
            seconds=settings.PAYSTACK_DEPOSIT_RECONCILE_INTERVAL_SECONDS
        )),
    ).order_by(PaystackDeposit.checked_at.asc().nulls_first(), PaystackDeposit.created_at)
      .limit(min(limit, settings.PAYSTACK_DEPOSIT_RECONCILE_BATCH))).all()
    for reference in references:
        try:
            finalize(db, reference)
        except HTTPException:
            db.rollback()
        row = db.get(PaystackDeposit, reference, with_for_update=True)
        if row is not None:
            row.checked_at = now
        db.commit()
        stats["deposits_checked"] += 1
    stats["withdrawals_checked"] = reconcile_withdrawals(db, now, limit) if current == "live" else 0
    return stats
