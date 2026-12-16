"""Distributed fixed windows use database time and the directly connected peer."""
import hashlib
import hmac

from fastapi import HTTPException, Request
from sqlalchemy import text

from app.core.config import settings
from app.database.database import SessionLocal

AUTH = {"login", "register", "forgot-password", "reset-password"}


def enforce_rate_limit(request: Request):
    if not (settings.ALPA_HOSTED_SECURITY or settings.ALPA_DEPLOYMENT_PREVIEW
            or request.url.path == "/api/v1/referrals/validate-code"
            or request.url.path.startswith(("/api/v1/auth/transaction-pin/reset/", "/api/v1/auth/device-session/"))):
        return
    if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return
    path = request.url.path.removeprefix("/api/v1/").split("/")
    if "webhook" in path:
        return
    if path[0] not in {"auth", "admin", "kyc", "paystack", "monnify", "utilities", "changenow", "bigisub", "referrals"}:
        return
    sensitive = len(path) >= 2 and (path[1] in AUTH or path[1] in {"email-change", "transaction-pin", "device-session"})
    scope = "/".join(path[:2]) if sensitive else path[0]
    limit = 12 if sensitive else 80
    peer = request.client.host if request.client else "unknown"
    actor = hmac.new(settings.SECRET_KEY.encode(), peer.encode(), hashlib.sha256).hexdigest()
    with SessionLocal.begin() as db:
        count, retry = db.execute(text("""
            INSERT INTO api_rate_windows (scope,actor,window_start,attempts)
            VALUES (:scope,:actor,floor(extract(epoch from now())/60)::bigint,1)
            ON CONFLICT (scope,actor,window_start) DO UPDATE
            SET attempts=least(api_rate_windows.attempts+1,:ceiling)
            RETURNING attempts, greatest(1, 60-(extract(epoch from now())::bigint % 60))
        """), {"scope": scope, "actor": actor, "ceiling": limit + 1}).one()
    if count > limit:
        raise HTTPException(429, "Too many requests.", headers={"Retry-After": str(retry)})
