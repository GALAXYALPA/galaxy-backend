"""Configured payment capabilities and customer-owned account snapshots."""
import re
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from sqlalchemy.orm import Session

from app.auth.admin import require_super_admin
from app.auth.dependencies import get_current_user
from app.auth.ngn import has_ngn_eligibility
from app.core.config import settings
from app.database.database import get_db
from app.models.paystack import PaystackVirtualAccount
from app.paystack.client import enabled

router = APIRouter(tags=["Payments"])


def paystack_capabilities():
    try:
        current = enabled()
        if settings.PAYSTACK_BASE_URL.rstrip("/") != "https://api.paystack.co":
            return None, False
    except HTTPException:
        return None, False
    return current, bool(settings.PAYSTACK_DVA_ENABLED and
                         re.fullmatch(r"[a-z0-9-]{1,80}", settings.PAYSTACK_DVA_BANK_SLUG))


@router.get("/payments/capabilities")
@router.get("/payments/deposit-methods")
def capabilities(response: Response, user=Depends(get_current_user), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    current, dedicated = paystack_capabilities()
    eligible = has_ngn_eligibility(db, user.id)
    return {
        "ngn_eligible": eligible,
        "paystack": {"mode": current, "checkout": bool(current and eligible), "dedicated": dedicated and eligible,
                     "minimum_kobo": settings.PAYSTACK_MIN_KOBO, "maximum_kobo": settings.PAYSTACK_MAX_KOBO,
                     "reason": "provider_unavailable" if current is None else "ngn_verification_required" if not eligible else None},
        "topify": {"dedicated": False, "reason": "merchant_settlement_verification_required"},
    }


@router.get("/payments/deposit-accounts")
@router.get("/payments/deposit-accounts/status")
def accounts(response: Response, user=Depends(get_current_user), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    current, dedicated = paystack_capabilities()
    if not dedicated or not has_ngn_eligibility(db, user.id):
        return []
    from app.api.v1.routes.paystack import account_summary

    account = db.get(PaystackVirtualAccount, (user.id, current))
    return [{"provider": "paystack", "mode": current, **account_summary(account)}]


@router.get("/admin/payments/capabilities")
def provider_admin(admin=Depends(require_super_admin)):
    current, dedicated = paystack_capabilities()
    return {"paystack": {"mode": current, "checkout": current is not None, "dedicated": dedicated,
                         "withdrawals": current == "live" and settings.PAYSTACK_WITHDRAWALS_ENABLED},
            "topify": {"dedicated": False, "reason": "merchant_settlement_verification_required"}}


@router.post("/payments/deposit-accounts/provision", status_code=202)
def provision(user=Depends(get_current_user), db: Session = Depends(get_db)):
    from app.paystack.provisioning import queue_account

    current, dedicated = paystack_capabilities()
    if not dedicated:
        raise HTTPException(503, "Paystack dedicated accounts are unavailable.")
    if not has_ngn_eligibility(db, user.id):
        raise HTTPException(403, "Independent NGN wallet verification is required.")
    queue_account(db, user.id, current)
    db.commit()
    return {"status": "queued"}


@router.get("/admin/payments/provisioning")
def provisioning_jobs(admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    from sqlalchemy import text

    return [dict(row) for row in db.execute(text("""
        SELECT user_id,mode,status,attempts,next_attempt FROM paystack_account_jobs
        ORDER BY next_attempt,user_id LIMIT 100
    """)).mappings()]


@router.post("/admin/payments/provisioning/backfill")
def backfill(request: Request, mode: Literal["test", "live"] = "test", dry_run: bool = True,
             limit: int = Query(25, ge=1, le=100), approval_reference: str | None = None,
             admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    from sqlalchemy import text
    from app.paystack.provisioning import queue_account
    from app.services.admin_audit import create_admin_audit_log

    candidates = db.scalars(text("""
        SELECT u.id FROM users u JOIN wallets w ON w.user_id=u.id AND w.currency='NGN'
        WHERE u.is_active AND lower(w.status)='active'
          AND u.first_name IS NOT NULL AND u.last_name IS NOT NULL AND u.phone IS NOT NULL
          AND (SELECT action FROM admin_audit_logs l
               WHERE l.resource_type='ngn_eligibility' AND l.resource_id=CAST(u.id AS text)
               ORDER BY l.created_at DESC,l.id DESC LIMIT 1)='ngn_eligibility_approved'
          AND NOT EXISTS (SELECT 1 FROM paystack_virtual_accounts a WHERE a.user_id=u.id AND a.mode=:mode)
          AND NOT EXISTS (SELECT 1 FROM paystack_account_jobs j WHERE j.user_id=u.id AND j.mode=:mode)
        ORDER BY u.id LIMIT :limit
    """), {"mode": mode, "limit": limit}).all()
    if dry_run:
        return {"dry_run": True, "candidates": len(candidates)}
    if not approval_reference or not re.fullmatch(r"[A-Za-z0-9._:/-]{5,100}", approval_reference):
        raise HTTPException(422, "An approved provisioning run reference is required.")
    if paystack_capabilities() != (mode, True):
        raise HTTPException(503, "Paystack dedicated accounts are unavailable in this mode.")
    for user_id in candidates:
        queue_account(db, user_id, mode)
    create_admin_audit_log(db, admin, "queue_backfill", "paystack_account_jobs", mode,
                           request=request, extra_data={"candidate_count": len(candidates),
                                                       "approval_reference": approval_reference})
    db.commit()
    return {"dry_run": False, "queued_candidates": len(candidates)}


@router.post("/admin/payments/provisioning/{identifier}/retry")
def retry_provisioning(identifier: UUID, request: Request, mode: Literal["test", "live"] = "test",
                       admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    from sqlalchemy import text
    from app.services.admin_audit import create_admin_audit_log

    result = db.execute(text("""
        UPDATE paystack_account_jobs SET status='queued',attempts=0,next_attempt=now(),claim=NULL
        WHERE user_id=:user AND mode=:mode AND status IN ('failed','review_required','ineligible')
    """), {"user": identifier, "mode": mode})
    if not result.rowcount:
        raise HTTPException(409, "This job is unavailable for retry.")
    create_admin_audit_log(db, admin, "retry", "paystack_account_job", str(identifier),
                           request=request, extra_data={"mode": mode})
    db.commit()
    return {"status": "queued"}
