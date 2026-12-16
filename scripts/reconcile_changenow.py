"""Reconcile existing ChangeNOW exchanges without creating new orders."""

import json

from app.changenow.reconciliation import reconcile_batch
from app.database.database import SessionLocal


if __name__ == "__main__":
    with SessionLocal() as session:
        print(json.dumps(reconcile_batch(session)))
