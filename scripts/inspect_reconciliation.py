"""Run a privacy-preserving, read-only reconciliation inspection pass.

This is safe for a Railway cron service while financial-writing reconciliation
is awaiting explicit operational approval. It performs SELECTs only and sets
the PostgreSQL transaction read-only before inspecting workflow counters.
"""

from datetime import datetime, timezone
import json
import os

from app.core.config import settings
from app.core.deployment import readiness
from app.database.database import engine
from app.services.reconciliation_inspection import inspect_reconciliation


def run() -> dict:
    if os.environ.get("RAILWAY_ENVIRONMENT_ID") and not settings.ALPA_HOSTED_SECURITY:
        raise RuntimeError("Hosted security configuration is required.")

    # Readiness checks migration compatibility and database reachability. The
    # inspection transaction below is explicitly read-only at the server.
    readiness()
    with engine.connect() as connection:
        connection.exec_driver_sql("SET TRANSACTION READ ONLY")
        tables = inspect_reconciliation(connection)
        connection.rollback()

    return {
        "status": "inspection_complete",
        "mode": "read_only",
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "tables": tables,
    }


if __name__ == "__main__":
    try:
        print(json.dumps(run(), separators=(",", ":"), sort_keys=True))
    except Exception as exc:
        # Do not emit exception text: provider or DB libraries can include
        # request metadata or connection details in messages.
        print(json.dumps({"status": "inspection_failed", "error_type": type(exc).__name__}))
        raise SystemExit(1) from None
    finally:
        engine.dispose()
