"""Transaction PIN status and verified-email, session-bound recovery."""
import hashlib
import hmac
import secrets
from email.message import EmailMessage

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user, oauth2_scheme
from app.auth.security import hash_transaction_pin, verify_password
from app.auth.sessions import authenticate
from app.bytid import lock_user
from app.core.config import settings
from app.database.database import get_db
from app.services.email_service import send_message

router = APIRouter(prefix="/auth/transaction-pin", tags=["Transaction PIN"])


class RecoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: SecretStr = Field(min_length=1, max_length=128)


class RecoveryConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    code: SecretStr = Field(min_length=43, max_length=43)
    pin: SecretStr = Field(min_length=4, max_length=4)


def digest(code):
    return hashlib.sha256(code.encode()).hexdigest()


def email_available():
    return all((settings.SMTP_HOST, settings.SMTP_USERNAME, settings.SMTP_PASSWORD, settings.SMTP_FROM_EMAIL))


def recovery_owner(db, user, credentials):
    if not lock_user(db, user.id):
        raise HTTPException(403, "Account is inactive.")
    _, session = authenticate(db, credentials.credentials, "customer")
    db.refresh(user)
    if session is None:
        raise HTTPException(401, "Sign in again to reset your PIN.")
    if not user.email_verified_at or not user.transaction_pin_hash:
        raise HTTPException(403, "PIN recovery requires a verified email and an existing PIN.")
    return {"owner": user.id, "session": session, "email": user.email}


@router.get("/status")
def status(response: Response, user=Depends(get_current_user), db: Session = Depends(get_db)):
    response.headers["Cache-Control"] = "no-store"
    locked = db.scalar(text("""
        SELECT blocked_until FROM transaction_pin_attempts
        WHERE user_id=:owner AND blocked_until > now()
    """), {"owner": user.id})
    return {"pin_set": bool(user.transaction_pin_hash), "pin_length": 4, "locked_until": locked,
            "recovery_available": bool(user.email_verified_at and user.transaction_pin_hash and email_available())}


@router.post("/reset/request", status_code=202)
def request_reset(body: RecoveryRequest, user=Depends(get_current_user), credentials=Depends(oauth2_scheme),
                  db: Session = Depends(get_db)):
    params = recovery_owner(db, user, credentials)
    if not verify_password(body.password.get_secret_value(), user.password_hash):
        raise HTTPException(403, "Reauthentication failed.")
    if not email_available():
        raise HTTPException(503, "PIN recovery email is unavailable.")
    code = secrets.token_urlsafe(32)
    issued = db.scalar(text("""
        INSERT INTO transaction_pin_recovery(user_id,session_id,email,digest,expires_at)
        VALUES (:owner,:session,:email,:digest,now()+interval '10 minutes')
        ON CONFLICT (user_id) DO UPDATE SET session_id=EXCLUDED.session_id,email=EXCLUDED.email,
          digest=EXCLUDED.digest,issued_at=now(),expires_at=EXCLUDED.expires_at,attempts=0
        WHERE transaction_pin_recovery.issued_at <= now()-interval '60 seconds'
        RETURNING user_id
    """), {**params, "digest": digest(code)})
    if issued is None:
        raise HTTPException(429, "Wait before requesting another code.", headers={"Retry-After": "60"})
    message = EmailMessage()
    message["Subject"] = "ALPA GALAXY transaction PIN reset"
    message["From"] = settings.SMTP_FROM_EMAIL
    message["To"] = user.email
    message.set_content(f"Enter this code in your signed-in ALPA GALAXY session: {code}\nIt expires in 10 minutes.")
    db.commit()
    try:
        send_message(message)
    except Exception:
        raise HTTPException(503, "PIN recovery email could not be sent.") from None
    return {"message": "Recovery code sent to your verified email."}


@router.post("/reset/confirm")
def confirm_reset(body: RecoveryConfirmation, user=Depends(get_current_user),
                  credentials=Depends(oauth2_scheme), db: Session = Depends(get_db)):
    params = recovery_owner(db, user, credentials)
    pin = body.pin.get_secret_value()
    if not (pin.isascii() and pin.isdecimal()):
        raise HTTPException(422, "Enter four ASCII digits.")
    challenge = db.scalar(text("""
        SELECT digest FROM transaction_pin_recovery
        WHERE user_id=:owner AND session_id=:session AND email=:email AND expires_at > now() AND attempts < 5
        FOR UPDATE
    """), params)
    if challenge is None:
        raise HTTPException(422, "Recovery code is invalid, expired or locked.")
    if not hmac.compare_digest(challenge, digest(body.code.get_secret_value())):
        db.execute(text("UPDATE transaction_pin_recovery SET attempts=attempts+1 WHERE user_id=:owner"), params)
        db.commit()
        raise HTTPException(422, "Recovery code is invalid, expired or locked.")
    user.transaction_pin_hash = hash_transaction_pin(pin)
    db.execute(text("DELETE FROM transaction_pin_recovery WHERE user_id=:owner"), params)
    db.execute(text("DELETE FROM transaction_pin_attempts WHERE user_id=:owner"), params)
    db.execute(text("""
        UPDATE auth_sessions SET revoked_at=now()
        WHERE subject=:owner AND realm='customer' AND revoked_at IS NULL
    """), params)
    db.commit()
    return {"message": "PIN reset. Sign in again.", "reauthentication_required": True}
