"""Bounded, read-only-provider utility reconciliation.

This path never submits or resubmits a supplier purchase. It reads an
existing provider transaction reference and delegates finalization to the
shared, row-locked reconciliation service.
"""
from datetime import datetime, timedelta, timezone
import logging

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.bigisub.errors import ProviderUncertain
from app.bigisub.purchases import PurchaseProvider, purchase_provider, reconcile
from app.core.config import settings
from app.models.utility_intent import UtilityIntent

logger = logging.getLogger(__name__)


def retry_delay(attempts: int) -> int:
    """Exponential backoff capped at one hour."""
    if attempts < 0:
        raise ValueError("Attempt count cannot be negative.")
    base = settings.BIGISUB_RECONCILIATION_BASE_SECONDS
    return min(3600, base * (2 ** min(max(attempts - 1, 0), 16)))


def reconcile_batch(db: Session, provider: PurchaseProvider | None = None, *, limit: int | None = None) -> dict:
    """Inspect due transactions. No provider purchase endpoint is called."""
    if not settings.BIGISUB_PURCHASES_ENABLED:
        return {"status": "disabled", "checked": 0, "fulfilled": 0, "refunded": 0, "pending": 0}
    provider = provider or purchase_provider(db)
    if provider is None:
        return {"status": "provider_unavailable", "checked": 0, "fulfilled": 0, "refunded": 0, "pending": 0}

    batch = limit if limit is not None else settings.BIGISUB_RECONCILIATION_BATCH
    if type(batch) is not int or not 1 <= batch <= 50:
        raise ValueError("Reconciliation batch must be between 1 and 50.")
    now = datetime.now(timezone.utc)
    candidates = db.scalars(
        select(UtilityIntent)
        .where(UtilityIntent.state.in_(("pending", "uncertain")),
               UtilityIntent.provider_id.is_not(None),
               UtilityIntent.reconciliation_attempts < settings.BIGISUB_RECONCILIATION_MAX_ATTEMPTS)
        .order_by(UtilityIntent.reconciliation_checked_at.asc().nullsfirst(), UtilityIntent.created_at.asc())
        .limit(batch * 4)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    ).all()
    due = [row for row in candidates if row.reconciliation_checked_at is None or
           now >= row.reconciliation_checked_at + timedelta(seconds=retry_delay(row.reconciliation_attempts))]
    due = due[:batch]
    if not due:
        db.rollback()
        return {"status": "ok", "checked": 0, "fulfilled": 0, "refunded": 0, "pending": 0}

    identifiers = [row.id for row in due]
    for row in due:
        row.reconciliation_attempts += 1
        row.reconciliation_checked_at = now
    db.commit()

    counts = {"status": "ok", "checked": 0, "fulfilled": 0, "refunded": 0, "pending": 0}
    for identifier in identifiers:
        try:
            row = reconcile(db, identifier, provider, restore=True)
            # Non-terminal provider observations do not commit in reconcile().
            db.commit()
        except ProviderUncertain:
            db.rollback()
            logger.warning("BigiSub provider status remains unconfirmed during automatic readback.")
            counts["pending"] += 1
            counts["checked"] += 1
            continue
        except Exception:
            db.rollback()
            logger.error("BigiSub automatic readback failed; purchase remains reserved for retry or review.")
            counts["pending"] += 1
            counts["checked"] += 1
            continue
        counts["checked"] += 1
        if row.state == "fulfilled":
            counts["fulfilled"] += 1
        elif row.state == "refunded":
            counts["refunded"] += 1
        else:
            counts["pending"] += 1
    return counts
