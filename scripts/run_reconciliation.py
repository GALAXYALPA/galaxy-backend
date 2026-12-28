"""Run bounded, financial-write-capable reconciliation work.

This can post already-confirmed provider outcomes to customer ledgers and
therefore requires an explicitly approved production schedule. It never
initiates a new provider payment or utility purchase.
"""
import json
import os

from sqlalchemy import text

from app.changenow.reconciliation import reconcile_batch
from app.bigisub.purchases import purchase_provider
from app.bigisub.reconciliation import reconcile_batch as reconcile_bigisub
from app.core.config import settings
from app.core.deployment import readiness, validate_preview
from app.database.database import SessionLocal, engine
from app.services.referrals import process_rewards
from app.paystack.provisioning import work_accounts
from app.paystack.reconciliation import reconcile_batch as reconcile_paystack
from app.paystack.client import enabled as paystack_enabled
from fastapi import HTTPException


def run():
    if os.environ.get("RAILWAY_ENVIRONMENT_ID") and not settings.ALPA_HOSTED_SECURITY:
        raise RuntimeError("Hosted security configuration is required.")
    validate_preview(settings)
    readiness()
    with engine.begin() as lock:
        if not lock.scalar(text("SELECT pg_try_advisory_xact_lock(914013605)")):
            return {"status": "overlap_skipped"}
        with SessionLocal.begin() as db:
            counts = db.execute(text("""
                SELECT
                 (SELECT count(*) FROM paystack_events WHERE NOT processed) AS paystack_events,
                 (SELECT count(*) FROM utility_intents WHERE state IN ('dispatching','pending','uncertain')) AS open_utilities,
                 (SELECT count(*) FROM crypto_exchanges WHERE status='creation_unknown') AS uncertain_exchanges,
                 (SELECT count(*) FROM kyc_attempts WHERE status='pending') AS pending_kyc
            """)).mappings().one()
            db.execute(text("DELETE FROM api_rate_windows WHERE window_start < floor(extract(epoch FROM now())/60)-1440"))
        result = {"status": "ok", **dict(counts)}
        with SessionLocal.begin() as db:
            result["referral_events"] = process_rewards(db)
        if os.environ.get("ALPA_CRON_CHANGENOW_READBACK") == "true" and settings.CHANGENOW_API_KEY:
            with SessionLocal() as session:
                result["changenow"] = reconcile_batch(session, limit=5)
        with SessionLocal() as db:
            result["paystack_account_jobs"] = work_accounts(db)
        # Explicit opt-in readback only. It never submits a BigiSub purchase.
        # Verified terminal results use the shared idempotent accounting path.
        if os.environ.get("ALPA_CRON_BIGISUB_READBACK") == "true":
            with SessionLocal() as session:
                result["bigisub_readback"] = reconcile_bigisub(session, purchase_provider(session))
        try:
            paystack_enabled()
        except HTTPException:
            pass
        else:
            with SessionLocal() as db:
                result["paystack"] = reconcile_paystack(db, limit=5)
        return result


if __name__ == "__main__":
    try:
        print(json.dumps(run()))
    except Exception:
        print('{"status":"failed","component":"reconciliation"}')
        raise SystemExit(1) from None
    finally:
        engine.dispose()
