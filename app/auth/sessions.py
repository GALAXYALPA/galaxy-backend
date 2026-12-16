from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

import jwt
from fastapi import HTTPException
from sqlalchemy import text

from app.core.config import settings


def issue_session(db, subject, realm):
    identifier = uuid4()
    expires = datetime.now(timezone.utc) + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    db.execute(text("INSERT INTO auth_sessions (id,subject,realm,expires_at) VALUES (:id,:owner,:realm,:expires)"),
               {"id": identifier, "owner": subject, "realm": realm, "expires": expires})
    db.commit()
    return jwt.encode({"sub": str(subject), "sid": str(identifier), "realm": realm, "exp": expires},
                      settings.SECRET_KEY, algorithm="HS256")


def authenticate(db, token, realm):
    try:
        claims = jwt.decode(token, settings.SECRET_KEY, algorithms=["HS256"], options={"require": ["sub", "exp"]})
        owner = UUID(claims["sub"])
        if "sid" not in claims and not (settings.ALPA_HOSTED_SECURITY or settings.ALPA_DEPLOYMENT_PREVIEW):
            return str(owner), None
        identifier = UUID(claims["sid"])
        if claims.get("realm") == realm and db.scalar(text("""
            SELECT 1 FROM auth_sessions WHERE id=:id AND subject=:owner AND realm=:realm
            AND revoked_at IS NULL AND expires_at > now()
        """), {"id": identifier, "owner": owner, "realm": realm}):
            return str(owner), identifier
    except (jwt.InvalidTokenError, ValueError, TypeError, KeyError):
        pass
    raise HTTPException(401, "Invalid or expired session.", headers={"WWW-Authenticate": "Bearer"})
