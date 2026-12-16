"""Verify a new email through the already configured SMTP transport."""
import hashlib
import secrets

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, EmailStr, Field, SecretStr
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.auth.security import verify_password
from app.core.config import settings
from app.database.database import get_db
from app.models.user import User
from app.services.email_service import send_email_change_challenge

router = APIRouter(prefix="/auth/email-change", tags=["Contact verification"])


class EmailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    email: EmailStr
    password: SecretStr = Field(min_length=1, max_length=256)


class Confirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: SecretStr = Field(min_length=32, max_length=64)


@router.post("/request", status_code=202)
def request_change(body: EmailRequest, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    owner = db.scalar(select(User).where(User.id == user.id).with_for_update(key_share=True)
                      .execution_options(populate_existing=True))
    if not owner.is_active or not verify_password(body.password.get_secret_value(), owner.password_hash):
        raise HTTPException(403, "Reauthentication failed.")
    generic = {"message": "If this address is eligible, a verification code will be sent."}
    email = str(body.email).lower()
    if not all((settings.SMTP_HOST, settings.SMTP_USERNAME, settings.SMTP_PASSWORD, settings.SMTP_FROM_EMAIL)):
        raise HTTPException(503, "Email verification is unavailable.")
    if db.scalar(select(User.id).where(User.email == email)):
        return generic
    code = secrets.token_urlsafe(32)
    db.execute(text("""INSERT INTO email_change_challenges (subject,email,digest,expires_at)
        VALUES (:owner,:email,:digest,now() + interval '15 minutes')
        ON CONFLICT (subject) DO UPDATE SET email=EXCLUDED.email,digest=EXCLUDED.digest,expires_at=EXCLUDED.expires_at"""),
        {"owner": owner.id, "email": email, "digest": hashlib.sha256(code.encode()).hexdigest()})
    try:
        send_email_change_challenge(email, code)
    except Exception:
        db.rollback()
        return generic
    db.commit()
    return generic


@router.post("/confirm")
def confirm_change(body: Confirmation, user: User = Depends(get_current_user), db: Session = Depends(get_db)):
    owner = db.scalar(select(User).where(User.id == user.id).with_for_update(key_share=True)
                      .execution_options(populate_existing=True))
    if not owner.is_active:
        raise HTTPException(403, "Account is inactive.")
    email = db.scalar(text("""DELETE FROM email_change_challenges WHERE subject=:owner
        AND digest=:digest AND expires_at > now() RETURNING email"""),
        {"owner": owner.id, "digest": hashlib.sha256(body.code.get_secret_value().encode()).hexdigest()})
    if email is None:
        raise HTTPException(422, "The code is invalid or expired.")
    owner.email = email
    owner.email_verified_at = func.now()
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(409, "The requested address is unavailable.") from None
    return {"reauthentication_required": True}
