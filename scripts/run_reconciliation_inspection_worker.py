"""Run sanitized, read-only reconciliation inspection on a Railway worker.

The worker intentionally has no provider clients and never performs ledger
updates. A PostgreSQL session advisory lock prevents overlapping replicas.
Heartbeat JSON is written to stdout for Railway log-based monitoring.
"""

from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import signal
from threading import Event
import time
from typing import Callable

from sqlalchemy import text

from app.core.config import settings
from app.core.deployment import readiness
from app.database.database import engine
from app.services.reconciliation_inspection import inspect_reconciliation

logger = logging.getLogger("reconciliation_inspection_worker")
LOCK_KEY = 0x414C50415245434F


def _emit(event: dict[str, object]) -> None:
    """Emit only operational metadata and aggregate inspection output."""
    print(json.dumps(event, separators=(",", ":"), sort_keys=True), flush=True)


def inspect_once(connect: Callable = engine.connect) -> dict[str, object]:
    """Inspect counts while holding a database-wide worker lease."""
    lock_connection = connect()
    locked = False
    try:
        if lock_connection.dialect.name != "postgresql":
            raise RuntimeError("Reconciliation inspection requires PostgreSQL.")
        locked = bool(
            lock_connection.scalar(
                text("SELECT pg_try_advisory_lock(:lock_key)"),
                {"lock_key": LOCK_KEY},
            )
        )
        lock_connection.commit()
        if not locked:
            return {"status": "skipped_lock"}

        readiness()
        with connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            tables = inspect_reconciliation(connection)
            connection.rollback()

        return {
            "status": "inspection_complete",
            "mode": "read_only",
            "tables": tables,
        }
    finally:
        if locked:
            try:
                lock_connection.scalar(
                    text("SELECT pg_advisory_unlock(:lock_key)"),
                    {"lock_key": LOCK_KEY},
                )
                lock_connection.commit()
            finally:
                lock_connection.close()
        else:
            lock_connection.close()


def run_cycle(
    max_retries: int,
    *,
    inspect: Callable[[], dict[str, object]] = inspect_once,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, object]:
    """Retry transient inspection failures with bounded exponential backoff."""
    started = time.monotonic()
    last_error_type = "unknown"
    for attempt in range(1, max_retries + 1):
        try:
            outcome = inspect()
            return {
                "event": "heartbeat",
                "checked_at": datetime.now(timezone.utc).isoformat(),
                "attempt": attempt,
                "duration_ms": round((time.monotonic() - started) * 1000),
                **outcome,
            }
        except Exception as exc:  # noqa: BLE001 - output must remain sanitized
            last_error_type = type(exc).__name__
            if attempt < max_retries:
                sleep(min(2 ** (attempt - 1), 30))

    logger.warning("Read-only inspection failed after %s attempts (%s).", max_retries, last_error_type)
    return {
        "event": "heartbeat",
        "status": "inspection_failed",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "attempts": max_retries,
        "duration_ms": round((time.monotonic() - started) * 1000),
        "error_type": last_error_type,
    }


def run_forever() -> None:
    if not settings.RECONCILIATION_INSPECTION_ENABLED:
        raise RuntimeError("Read-only reconciliation inspection worker is disabled.")
    if not settings.ALPA_HOSTED_SECURITY:
        raise RuntimeError("Hosted security configuration is required.")

    stop_event = Event()

    def request_stop(_signum, _frame):
        stop_event.set()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    _emit({
        "event": "worker_started",
        "mode": "read_only",
        "interval_seconds": settings.RECONCILIATION_INSPECTION_INTERVAL_SECONDS,
    })
    while not stop_event.is_set():
        _emit(run_cycle(settings.RECONCILIATION_INSPECTION_MAX_RETRIES))
        stop_event.wait(settings.RECONCILIATION_INSPECTION_INTERVAL_SECONDS)
    _emit({"event": "worker_stopped", "mode": "read_only"})


if __name__ == "__main__":
    try:
        run_forever()
    except Exception as exc:  # noqa: BLE001 - prevent secret-bearing error output
        logger.error("Read-only inspection worker could not start (%s).", type(exc).__name__)
        raise SystemExit(1) from None
    finally:
        engine.dispose()
