from datetime import datetime, timedelta, timezone

from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.auth.security import verify_transaction_pin
from app.bytid import lock_user
from app.models.paystack_withdrawal import TransactionPinAttempts
from app.models.user import User


ATTEMPTS = 5
WINDOW = timedelta(minutes=15)


def check_transaction_pin(db: Session, user: User, pin: str) -> None:
    if not lock_user(db, user.id):
        raise HTTPException(403, "Account is inactive.")
    db.refresh(user, attribute_names=["transaction_pin_hash"])
    if not user.transaction_pin_hash:
        raise HTTPException(400, "Transaction PIN has not been set.")

    now = datetime.now(timezone.utc)
    attempts = db.get(TransactionPinAttempts, user.id)
    if attempts and attempts.blocked_until and attempts.blocked_until > now:
        seconds = max(1, int((attempts.blocked_until - now).total_seconds()) + 1)
        raise HTTPException(429, "Transaction PIN is temporarily locked.", headers={"Retry-After": str(seconds)})
    if verify_transaction_pin(pin, user.transaction_pin_hash):
        if attempts:
            attempts.failures = 0
            attempts.blocked_until = None
            attempts.window_started_at = now
        return
    if attempts is None:
        attempts = TransactionPinAttempts(user_id=user.id, failures=0, window_started_at=now)
        db.add(attempts)
    if now - attempts.window_started_at >= WINDOW or attempts.blocked_until is not None:
        attempts.failures = 0
        attempts.window_started_at = now
        attempts.blocked_until = None
    attempts.failures += 1
    blocked = attempts.failures >= ATTEMPTS
    if blocked:
        attempts.blocked_until = now + WINDOW
    db.commit()
    if blocked:
        raise HTTPException(429, "Transaction PIN is temporarily locked.", headers={"Retry-After": "900"})
    raise HTTPException(401, "Invalid transaction PIN.")
