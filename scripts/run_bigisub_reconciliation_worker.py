"""Dedicated utility-only BigiSub status reconciliation worker.

This process only verifies transactions that already have a supplier
reference. It never calls a supplier purchase endpoint. Reconciliation
finalization is delegated to app.bigisub.reconciliation, which uses the
existing row-locked, idempotent ledger and refund paths.
"""
from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import signal
from threading import Event
import time
from typing import Callable

from redis import Redis
from sqlalchemy import text

from app.bigisub.purchases import purchase_provider
from app.bigisub.reconciliation import reconcile_batch
from app.core.config import settings
from app.core.deployment import validate_hosted
from app.database.database import SessionLocal, engine

logger = logging.getLogger("bigisub_utility_reconciliation_worker")
LOCK_KEY = 0x414C504142535245
HEARTBEAT_KEY = "alpa:worker:bigisub-utility-reconciliation:heartbeat:v1"


def publish_heartbeat(client: Redis, event: dict[str, object], interval: int) -> None:
    """Persist a short-lived, sanitized monitoring heartbeat in shared Redis."""
    safe = {
        "checked_at": event["checked_at"],
        "cycle_status": event.get("cycle_status", "error"),
        "checked": event.get("checked", 0),
        "fulfilled": event.get("fulfilled", 0),
        "refunded": event.get("refunded", 0),
        "pending": event.get("pending", 0),
    }
    client.set(HEARTBEAT_KEY, json.dumps(safe, separators=(",", ":")), ex=max(60, interval * 3))


def run_cycle(
    reconcile: Callable[[], dict[str, object]],
    heartbeat: Callable[[dict[str, object]], None],
) -> dict[str, object]:
    """Run one status-only batch and publish aggregate counts without IDs."""
    started = time.monotonic()
    try:
        result = reconcile()
        event: dict[str, object] = {
            "event": "reconciliation_heartbeat",
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "cycle_status": result.get("status", "unknown"),
            "checked": result.get("checked", 0),
            "fulfilled": result.get("fulfilled", 0),
            "refunded": result.get("refunded", 0),
            "pending": result.get("pending", 0),
            "duration_ms": round((time.monotonic() - started) * 1000),
        }
    except Exception as exc:  # noqa: BLE001 - log only an exception type
        event = {
            "event": "reconciliation_heartbeat",
            "checked_at": datetime.now(timezone.utc).isoformat(),
            "cycle_status": "error",
            "checked": 0,
            "fulfilled": 0,
            "refunded": 0,
            "pending": 0,
            "duration_ms": round((time.monotonic() - started) * 1000),
            "error_type": type(exc).__name__,
        }
        logger.error("BigiSub reconciliation cycle failed error_type=%s", type(exc).__name__)
    heartbeat(event)
    print(json.dumps(event, separators=(",", ":"), sort_keys=True), flush=True)
    return event


def reconcile_once() -> dict[str, object]:
    with SessionLocal() as db:
        provider = purchase_provider(db)
        return reconcile_batch(db, provider)


def run_forever() -> None:
    if not settings.BIGISUB_RECONCILIATION_WORKER_ENABLED:
        raise RuntimeError("BigiSub utility reconciliation worker is disabled.")
    if not settings.ALPA_HOSTED_SECURITY:
        raise RuntimeError("Hosted security configuration is required.")
    if not settings.BIGISUB_PURCHASES_ENABLED:
        raise RuntimeError("BigiSub provider verification is not configured.")

    validate_hosted(settings)
    from app.core.deployment import readiness

    readiness()
    stop_event = Event()

    def request_stop(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    redis = Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=2,
        socket_timeout=2,
    )
    lock_connection = None
    locked = False
    interval = settings.BIGISUB_RECONCILIATION_INTERVAL_SECONDS
    try:
        redis.ping()
        lock_connection = engine.connect()
        if lock_connection.dialect.name != "postgresql":
            raise RuntimeError("BigiSub reconciliation requires PostgreSQL advisory locks.")
        locked = bool(lock_connection.scalar(
            text("SELECT pg_try_advisory_lock(:lock_key)"), {"lock_key": LOCK_KEY},
        ))
        lock_connection.commit()
        if not locked:
            raise RuntimeError("Another BigiSub reconciliation worker holds the database lease.")

        logger.info("BigiSub utility reconciliation worker started interval_seconds=%s", interval)
        while not stop_event.is_set():
            run_cycle(reconcile_once, lambda event: publish_heartbeat(redis, event, interval))
            stop_event.wait(interval)
        logger.info("BigiSub utility reconciliation worker stopped gracefully")
    finally:
        if lock_connection is not None:
            if locked:
                try:
                    lock_connection.scalar(
                        text("SELECT pg_advisory_unlock(:lock_key)"), {"lock_key": LOCK_KEY},
                    )
                    lock_connection.commit()
                except Exception:  # noqa: BLE001 - release the connection on shutdown
                    logger.warning("BigiSub reconciliation advisory lock release failed")
            lock_connection.close()
        redis.close()
        engine.dispose()


if __name__ == "__main__":
    try:
        run_forever()
    except Exception as exc:  # noqa: BLE001 - no URLs or credentials in startup logs
        logger.error("BigiSub reconciliation worker could not start error_type=%s", type(exc).__name__)
        raise SystemExit(1) from None
