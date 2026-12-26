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


def paystack_unavailable_reason():
    from app.core.deployment import hosted_provider_unavailability

    recorded = hosted_provider_unavailability()
    if "paystack" in recorded:
        return recorded["paystack"]
    if "paystack_live" in recorded:
        return recorded["paystack_live"]
    if "paystack_dedicated_accounts" in recorded:
        return recorded["paystack_dedicated_accounts"]
    if "paystack_withdrawals" in recorded:
        return recorded["paystack_withdrawals"]
    if settings.PAYSTACK_BASE_URL.rstrip("/") != "https://api.paystack.co":
        return "provider_configuration_invalid"
    key = settings.PAYSTACK_SECRET_KEY.get_secret_value()
    if not key.startswith(("sk_test_", "sk_live_")):
        return "provider_credentials_unavailable"
    if not settings.PAYSTACK_ENABLED:
        return "provider_disabled_by_configuration"
    if key.startswith("sk_live_") and not settings.PAYSTACK_LIVE_ENABLED:
        return "live_operations_disabled"
    return "provider_unavailable"


def safe_provider_status():
    """Return configuration facts only. This deliberately makes no provider calls."""
    from app.core.deployment import hosted_provider_unavailability

    secret = settings.PAYSTACK_SECRET_KEY.get_secret_value()
    public = settings.PAYSTACK_PUBLIC_KEY
    webhook = settings.PAYSTACK_WEBHOOK_SECRET.get_secret_value()
    key_mode = "live" if secret.startswith("sk_live_") else "test" if secret.startswith("sk_test_") else None
    try:
        current = enabled()
        paystack_enabled = settings.PAYSTACK_BASE_URL.rstrip("/") == "https://api.paystack.co"
    except HTTPException:
        current, paystack_enabled = None, False
    bank_slug_valid = bool(re.fullmatch(r"[a-z0-9-]{1,80}", settings.PAYSTACK_DVA_BANK_SLUG))
    topify_key = settings.TOPIFY_SECRET_KEY.get_secret_value()
    topify_webhook = settings.TOPIFY_WEBHOOK_SECRET.get_secret_value()
    if not settings.TOPIFY_SANDBOX_ENABLED:
        topify_reason = "sandbox_disabled"
    elif not topify_key.startswith("sk_test_") or not topify_webhook:
        topify_reason = "sandbox_credentials_unavailable"
    elif not getattr(settings, "TOPIFY_BUSINESS_ID", "").strip():
        topify_reason = "approved_business_id_required"
    else:
        topify_reason = "merchant_entitlement_and_settlement_not_confirmed"
    return {
        "paystack": {
            "mode": key_mode,
            "enabled": bool(paystack_enabled and current is not None),
            "credential_configured": bool(secret),
            "credential_valid_format": key_mode is not None,
            "public_key_configured": bool(public),
            "webhook_verification_configured": bool(webhook) or bool(secret),
            "availability_reason": paystack_unavailable_reason(),
            "merchant_verification": "not_confirmed",
            "api_connectivity": "not_probed",
            "dedicated_account_flag_enabled": bool(settings.PAYSTACK_DVA_ENABLED),
            "provider_slug_configured": bank_slug_valid,
            "dedicated_account_availability": "not_confirmed",
            "withdrawals_enabled": bool(current == "live" and settings.PAYSTACK_WITHDRAWALS_ENABLED),
        },
        "topify": {
            "mode": "test" if topify_key.startswith("sk_test_") else
                    "live" if topify_key.startswith("sk_live_") else None,
            "enabled": False,
            "credential_configured": bool(topify_key),
            "webhook_verification_configured": bool(topify_webhook),
            "merchant_verification": "not_confirmed",
            "settlement_verification": "required",
            "api_connectivity": "not_probed",
            "dedicated_account_availability": "not_confirmed",
            "business_id_configured": bool(getattr(settings, "TOPIFY_BUSINESS_ID", "").strip()),
            "availability_reason": topify_reason,
        },
        "other_provider_availability": hosted_provider_unavailability(),
    }


@router.get("/payments/capabilities")
@router.get("/payments/deposit-methods")
def capabilities(response: Response, user=Depends(get_current_user), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    current, dedicated = paystack_capabilities()
    eligible = has_ngn_eligibility(db, user.id)
    from app.services.topify_deposits import sandbox_ready
    return {
        "ngn_eligible": eligible,
        "paystack": {"mode": current, "checkout": bool(current and eligible), "dedicated": dedicated and eligible,
                     "minimum_kobo": settings.PAYSTACK_MIN_KOBO, "maximum_kobo": settings.PAYSTACK_MAX_KOBO,
                     "reason": paystack_unavailable_reason() if current is None else "ngn_eligibility_required" if not eligible else None,
                     "dedicated_reason": (paystack_unavailable_reason() if current is None else
                                          "ngn_eligibility_required" if not eligible else
                                          "dedicated_accounts_disabled" if not settings.PAYSTACK_DVA_ENABLED else
                                          "dedicated_account_bank_not_configured" if not dedicated else
                                          "merchant_entitlement_not_confirmed")},
        "topify": {"dedicated": False,
                   "sandbox_provisioning_available": bool(eligible and sandbox_ready()),
                   "reason": safe_provider_status()["topify"]["availability_reason"]},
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
            "topify": {"dedicated": False,
                       "reason": safe_provider_status()["topify"]["availability_reason"]}}


@router.get("/admin/payments/status")
def provider_status(admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    """Safe operator view. No credentials or network probes are returned or performed."""
    from sqlalchemy import text

    status = safe_provider_status()
    status["paystack"]["provisioning"] = dict(db.execute(text("""
        SELECT count(*) FILTER (WHERE status IN ('queued','pending')) AS pending,
               count(*) FILTER (WHERE status IN ('failed','review_required','ineligible')) AS failed
        FROM paystack_account_jobs
    """)).mappings().one())
    status["paystack"]["deposits"] = dict(db.execute(text("""
        SELECT count(*) FILTER (WHERE status IN ('pending','held')) AS pending,
               count(*) FILTER (WHERE status IN ('failed','reversed')) AS failed
        FROM paystack_deposits
    """)).mappings().one())
    status["topify"]["quarantined_events"] = db.scalar(text("SELECT count(*) FROM topify_events"))
    status["topify"]["last_signed_event_at"] = db.scalar(text("SELECT max(received_at) FROM topify_events"))
    status["topify"]["deposits"] = dict(db.execute(text("""
        SELECT count(*) FILTER (WHERE status IN ('pending_verification','unknown_account','verified_hold')) AS pending,
               count(*) FILTER (WHERE status='credited') AS credited,
               count(*) FILTER (WHERE status IN ('failed','review_required')) AS failed
        FROM topify_deposits
    """)).mappings().one())
    return status


@router.post("/admin/payments/probe")
def probe_providers(request: Request, admin=Depends(require_super_admin), db: Session = Depends(get_db)):
    """Perform explicitly requested, read-only sandbox connectivity checks.

    This endpoint deliberately excludes live keys and never reports provider
    response bodies. A reachable API does not prove merchant entitlement.
    """
    from app.paystack.client import connectivity_probe as paystack_probe
    from app.services.topify import TopifyClient
    from app.services.admin_audit import create_admin_audit_log

    paystack_result = paystack_probe()
    topify_result = TopifyClient().connectivity_probe()

    create_admin_audit_log(
        db, admin, "read_only_provider_probe", "payment_providers", "paystack,topify",
        request=request, extra_data={
            "paystack_connectivity": paystack_result["connectivity"],
            "topify_connectivity": topify_result["connectivity"],
        },
    )
    db.commit()
    return {
        "paystack": {**paystack_result, "merchant_entitlement": "not_confirmed"},
        "topify": {**topify_result, "merchant_entitlement": "not_confirmed"},
        "live_operations_enabled": False,
    }


@router.post("/payments/deposit-accounts/provision", status_code=202)
def provision(user=Depends(get_current_user), db: Session = Depends(get_db)):
    from app.paystack.provisioning import queue_account

    current, dedicated = paystack_capabilities()
    if not dedicated:
        raise HTTPException(503, "Paystack dedicated accounts are unavailable.")
    if not has_ngn_eligibility(db, user.id):
        raise HTTPException(403, "NGN wallet eligibility requirements are not satisfied.")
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
