"""Reconcile due Topify test deposits without creating or resubmitting payments."""
from sqlalchemy import func, select

from app.core.config import settings
from app.database.database import SessionLocal
from app.models.topify import TopifyDeposit
from app.services.topify_deposits import reconcile_one


def main() -> int:
    if not settings.TOPIFY_SANDBOX_ENABLED or not settings.TOPIFY_SECRET_KEY.get_secret_value().startswith("sk_test_"):
        print("{\"deposits_checked\":0,\"provider_available\":false}")
        return 0
    checked = 0
    with SessionLocal() as db:
        references = db.scalars(select(TopifyDeposit.reference).where(
            TopifyDeposit.status.in_(("pending_verification", "verified_hold", "unknown_account")),
            TopifyDeposit.next_attempt <= func.now(),
        ).order_by(TopifyDeposit.next_attempt, TopifyDeposit.reference).limit(100)).all()
        for reference in references:
            row = reconcile_one(db, reference)
            if row is not None:
                db.commit()
                checked += 1
    print(f"{{\"deposits_checked\":{checked},\"provider_available\":true}}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
