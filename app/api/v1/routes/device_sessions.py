"""Password-enrolled, rotating refresh credentials for the mobile secure vault."""
import hashlib
import re
import secrets
from datetime import datetime, timedelta, timezone
from uuid import UUID

import jwt
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import text
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user, oauth2_scheme
from app.auth.security import verify_password
from app.auth.sessions import authenticate
from app.bytid import lock_user
from app.core.config import settings
from app.database.database import get_db

router = APIRouter(prefix="/auth/device-session", tags=["Device sessions"])


class Enrollment(BaseModel):
    model_config = ConfigDict(extra="forbid")
    password: SecretStr = Field(min_length=1, max_length=128)


class Refresh(BaseModel):
    model_config = ConfigDict(extra="forbid")
    refresh_token: SecretStr = Field(min_length=80, max_length=80)


def new_credential(session):
    token = f"{session}.{secrets.token_urlsafe(32)}"
    return token, checksum(token)


def checksum(value):
    return hashlib.sha256(value.encode()).hexdigest()


@router.post("/enroll")
def enroll(body: Enrollment, response: Response, user=Depends(get_current_user),
           credentials=Depends(oauth2_scheme), db: Session = Depends(get_db)):
    if not lock_user(db, user.id):
        raise HTTPException(403, "Account is inactive.")
    db.refresh(user)
    _, session = authenticate(db, credentials.credentials, "customer")
    if session is None or not verify_password(body.password.get_secret_value(), user.password_hash):
        raise HTTPException(403, "Password authentication is required.")
    token, hashed = new_credential(session)
    db.execute(text("""
        INSERT INTO device_refresh_sessions(session_id,digest,expires_at)
        VALUES (:session,:digest,now()+interval '14 days')
        ON CONFLICT (session_id) DO UPDATE SET digest=EXCLUDED.digest,expires_at=EXCLUDED.expires_at
    """), {"session": session, "digest": hashed})
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"session_id": session, "refresh_token": token}


@router.post("/refresh")
def refresh(body: Refresh, response: Response, db: Session = Depends(get_db)):
    token = body.refresh_token.get_secret_value()
    identifier, _, secret = token.partition(".")
    try:
        session = UUID(identifier)
    except ValueError:
        raise HTTPException(401, "Invalid device credential.") from None
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", secret):
        raise HTTPException(401, "Invalid device credential.")
    owner = db.scalar(text("SELECT subject FROM auth_sessions WHERE id=:id AND realm='customer'"),
                      {"id": session})
    if owner is None or not lock_user(db, owner):
        raise HTTPException(401, "Invalid device credential.")
    hashed = checksum(token)
    stored = db.scalar(text("""
        SELECT d.digest FROM device_refresh_sessions d JOIN auth_sessions s ON s.id=d.session_id
        WHERE d.session_id=:id AND d.expires_at > now() AND s.revoked_at IS NULL FOR UPDATE OF d,s
    """), {"id": session})
    if stored != hashed:
        if stored and db.scalar(text("""
            SELECT 1 FROM spent_device_refresh_tokens WHERE session_id=:id AND digest=:digest
        """), {"id": session, "digest": hashed}):
            db.execute(text("UPDATE auth_sessions SET revoked_at=now() WHERE id=:id"), {"id": session})
            db.commit()
        raise HTTPException(401, "Invalid or expired device credential.")
    fresh, next_hash = new_credential(session)
    expires = datetime.now(timezone.utc) + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    db.execute(text("""
        INSERT INTO spent_device_refresh_tokens(digest,session_id) VALUES (:digest,:id)
    """), {"digest": hashed, "id": session})
    db.execute(text("UPDATE device_refresh_sessions SET digest=:digest WHERE session_id=:id"),
               {"digest": next_hash, "id": session})
    db.execute(text("UPDATE auth_sessions SET expires_at=:expires WHERE id=:id"),
               {"expires": expires, "id": session})
    access = jwt.encode({"sub": str(owner), "sid": str(session), "realm": "customer", "exp": expires},
                        settings.SECRET_KEY, algorithm="HS256")
    db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"access_token": access, "refresh_token": fresh, "session_id": session}


@router.delete("/{identifier}", status_code=204)
def disable(identifier: UUID, user=Depends(get_current_user), db: Session = Depends(get_db)):
    lock_user(db, user.id)
    db.execute(text("""
        DELETE FROM device_refresh_sessions d USING auth_sessions s
        WHERE d.session_id=s.id AND s.id=:id AND s.subject=:owner AND s.realm='customer'
    """), {"id": identifier, "owner": user.id})
    db.commit()
    return Response(status_code=204)
