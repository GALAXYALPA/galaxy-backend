"""Durable Paystack account provisioning queue."""
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import text

from app.auth.ngn import has_ngn_eligibility
from app.core.config import settings
from app.models.paystack import PaystackVirtualAccount
from app.models.user import User
from app.paystack.client import enabled
from app.paystack.customers import DVA_CONSENT_VERSION, assign_account


def queue_account(db, user_id, mode):
    db.execute(text("""
        INSERT INTO paystack_account_jobs(user_id,mode) VALUES (:user,:mode) ON CONFLICT DO NOTHING
    """), {"user": user_id, "mode": mode})


def work_accounts(db, limit=10):
    if not settings.PAYSTACK_DVA_ENABLED:
        return 0
    try:
        mode = enabled()
    except HTTPException:
        return 0
    count = 0
    for _ in range(limit):
        claim = uuid4()
        job = db.execute(text("""
            UPDATE paystack_account_jobs j SET claim=:claim, attempts=j.attempts+1,
              next_attempt=now()+interval '5 minutes'
            WHERE (j.user_id,j.mode)=(SELECT user_id,mode FROM paystack_account_jobs
              WHERE mode=:mode AND status IN ('queued','pending') AND next_attempt <= now()
              ORDER BY next_attempt,user_id LIMIT 1 FOR UPDATE SKIP LOCKED)
            RETURNING user_id,attempts
        """), {"claim": claim, "mode": mode}).one_or_none()
        db.commit()
        if job is None:
            break
        try:
            user = db.get(User, job.user_id)
            existing = db.get(PaystackVirtualAccount, (job.user_id, mode))
            if not has_ngn_eligibility(db, job.user_id):
                status = "ineligible"
            elif existing is None or existing.consent_version != DVA_CONSENT_VERSION:
                status = "consent_required"
            else:
                account = assign_account(db, user, consent_version=DVA_CONSENT_VERSION)
                status = account.status if account.status in {"pending", "active", "failed"} else "failed"
        except HTTPException as exc:
            db.rollback()
            status = "pending" if exc.status_code in (409, 429, 502, 503) else "failed"
        if status == "pending" and job.attempts >= 8:
            status = "review_required"
        db.execute(text("""
            UPDATE paystack_account_jobs SET status=:status,claim=NULL
            WHERE user_id=:user AND mode=:mode AND claim=:claim
        """), {"status": status, "user": job.user_id, "mode": mode, "claim": claim})
        if status == "active":
            db.execute(text("""
                INSERT INTO customer_notifications(user_id,event_key,category,title,message)
                VALUES (:user,:event,'wallet','Deposit account available',
                        'Open Add Money to view your Paystack bank details.')
                ON CONFLICT DO NOTHING
            """), {"user": job.user_id, "event": f"paystack:account:{mode}"})
        db.commit()
        count += 1
    return count
