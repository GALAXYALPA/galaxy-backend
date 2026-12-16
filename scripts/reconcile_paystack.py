"""Run one bounded reconciliation batch. Invoke as python -m scripts.reconcile_paystack."""

import json

from app.database.database import SessionLocal
from app.paystack.reconciliation import reconcile_batch


if __name__ == "__main__":
    with SessionLocal() as db:
        print(json.dumps(reconcile_batch(db)))
