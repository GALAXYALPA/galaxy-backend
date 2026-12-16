import hashlib
import secrets
from datetime import datetime, timedelta, timezone

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from app.auth.security import hash_password
from app.models.password_reset_token import PasswordResetToken
from app.models.user import User


RESET_TOKEN_EXPIRE_MINUTES = 30


def generate_reset_token() -> str:
    return secrets.token_urlsafe(32)


def hash_reset_token(token: str) -> str:
    return hashlib.sha256(
        token.encode("utf-8")
    ).hexdigest()


def create_password_reset_token(
    db: Session,
    user: User,
) -> tuple[PasswordResetToken, str]:
    token = generate_reset_token()

    token_hash = hash_reset_token(token)

    expires_at = (
        datetime.now(timezone.utc)
        + timedelta(minutes=RESET_TOKEN_EXPIRE_MINUTES)
    )

    reset_token = PasswordResetToken(
        user_id=user.id,
        token_hash=token_hash,
        expires_at=expires_at,
    )

    db.add(reset_token)
    db.flush()

    return reset_token, token


def reset_password(
    db: Session,
    token: str,
    new_password: str,
) -> User:
    token_hash = hash_reset_token(token)

    owner = db.scalar(select(PasswordResetToken.user_id).where(PasswordResetToken.token_hash == token_hash))
    if owner is None:
        raise ValueError("Invalid password reset token.")
    user = db.scalar(select(User).where(User.id == owner).with_for_update(key_share=True))
    reset_token = db.scalar(select(PasswordResetToken).where(
        PasswordResetToken.token_hash == token_hash).with_for_update())
    now = datetime.now(timezone.utc)
    if not user or not user.is_active or not reset_token or reset_token.used_at or reset_token.expires_at <= now:
        raise ValueError("Invalid password reset token.")

    user.password_hash = hash_password(
        new_password
    )

    db.execute(update(PasswordResetToken).where(PasswordResetToken.user_id == owner,
        PasswordResetToken.used_at.is_(None)).values(used_at=now))

    db.commit()
    db.refresh(user)

    return user