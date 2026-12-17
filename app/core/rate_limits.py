"""Distributed fixed windows use database time and the directly connected peer."""
import hashlib
import hmac
import logging

from fastapi import HTTPException, Request, WebSocket
from starlette.requests import HTTPConnection
from sqlalchemy import text

from app.core.config import settings
from app.database.database import SessionLocal

AUTH = {"login", "register", "forgot-password", "reset-password"}
logger = logging.getLogger(__name__)


def _enforce_rate_limit(connection: HTTPConnection):
    """Apply a distributed fixed window using only the directly connected peer."""
    path_value = connection.url.path
    is_websocket = connection.scope.get("type") == "websocket"
    method = connection.scope.get("method", "WEBSOCKET" if is_websocket else "GET")
    if not (settings.ALPA_HOSTED_SECURITY or settings.ALPA_DEPLOYMENT_PREVIEW
            or path_value == "/api/v1/referrals/validate-code"
            or path_value.startswith(("/api/v1/auth/transaction-pin/reset/", "/api/v1/auth/device-session/", "/api/v1/support/"))):
        return
    if not is_websocket and method not in {"POST", "PUT", "PATCH", "DELETE"}:
        return
    path = path_value.removeprefix("/api/v1/").split("/")
    if "webhook" in path:
        return
    if path[0] not in {"auth", "admin", "kyc", "paystack", "monnify", "utilities", "changenow", "bigisub", "referrals", "support"}:
        return
    sensitive = len(path) >= 2 and (path[1] in AUTH or path[1] in {"email-change", "transaction-pin", "device-session"})
    scope = "/".join(path[:2]) if sensitive else path[0]
    limit = 12 if sensitive else 80
    peer = connection.client.host if connection.client else "unknown"
    actor = hmac.new(settings.SECRET_KEY.encode(), peer.encode(), hashlib.sha256).hexdigest()
    try:
        with SessionLocal.begin() as db:
            count, retry = db.execute(text("""
                INSERT INTO api_rate_windows (scope,actor,window_start,attempts)
                VALUES (:scope,:actor,floor(extract(epoch from now())/60)::bigint,1)
                ON CONFLICT (scope,actor,window_start) DO UPDATE
                SET attempts=least(api_rate_windows.attempts+1,:ceiling)
                RETURNING attempts, greatest(1, 60-(extract(epoch from now())::bigint % 60))
            """), {"scope": scope, "actor": actor, "ceiling": limit + 1}).one()
    except Exception as exc:
        logger.error("Distributed API rate-limit check failed (%s).", type(exc).__name__)
        raise
    if count > limit:
        raise HTTPException(429, "Too many requests.", headers={"Retry-After": str(retry)})


def enforce_rate_limit(request: Request):
    """HTTP entry point used by the HTTP-only rate-limit middleware."""
    _enforce_rate_limit(request)


def enforce_websocket_rate_limit(websocket: WebSocket):
    """Limit authenticated WebSocket handshakes without HTTP Request injection."""
    _enforce_rate_limit(websocket)
