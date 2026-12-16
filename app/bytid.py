import hashlib
import hmac
import time
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.core.config import settings
from app.database.database import get_db
from app.models.kyc_attempt import KycAttempt
from app.models.user import User


def lock_user(db: Session, user_id: UUID) -> bool:
    # Serialize customer changes while allowing notification foreign-key checks.
    active = db.scalar(select(User.is_active).where(User.id == user_id).with_for_update(key_share=True))
    if active is None:
        raise HTTPException(404, "User not found.")
    return active


def latest_attempt(
    db: Session, user_id: UUID, *, environment: str | None = None,
) -> KycAttempt | None:
    return db.scalar(
        select(KycAttempt)
        .where(KycAttempt.user_id == user_id, KycAttempt.environment == (environment or settings.BYTID_ENVIRONMENT))
        .order_by(KycAttempt.created_at.desc(), KycAttempt.id.desc())
        .limit(1)
    )


def has_approved_kyc(db: Session, user_id: UUID) -> bool:
    if settings.BYTID_ENVIRONMENT != "live":
        return False
    attempt = latest_attempt(db, user_id)
    return attempt is not None and attempt.status == "approved"


def require_approved_kyc(
    user: User = Depends(get_current_user), db: Session = Depends(get_db)
) -> User:
    if not lock_user(db, user.id) or not has_approved_kyc(db, user.id):
        raise HTTPException(403, "Approved KYC is required.")
    return user


def provider_request(method: str, path: str, **kwargs) -> dict:
    prefix = "uvk_live_" if settings.BYTID_ENVIRONMENT == "live" else "uvk_test_"
    if not settings.BYTID_API_KEY.startswith(prefix):
        raise HTTPException(503, "BytID is unavailable.")
    try:
        response = httpx.request(
            method,
            f"https://api.bytid.com/v1/kyc/requests{path}",
            headers={"Authorization": f"Bearer {settings.BYTID_API_KEY}"},
            timeout=httpx.Timeout(4, connect=2),
            **kwargs,
        )
        response.raise_for_status()
        envelope = response.json()
        if isinstance(envelope, dict) and envelope.get("success") is True:
            result = envelope.get("data")
            if isinstance(result, dict):
                return result
    except (httpx.HTTPError, ValueError):
        pass
    raise HTTPException(502, "BytID returned no usable result.")


def validate_result(result: dict, reference: UUID) -> UUID:
    try:
        provider_id = UUID(result["id"])
    except (KeyError, TypeError, ValueError, AttributeError):
        raise HTTPException(502, "BytID returned an invalid request ID.") from None
    if result.get("reference") != str(reference) or result.get("environment") != settings.BYTID_ENVIRONMENT:
        raise HTTPException(502, "BytID returned a result for a different request.")
    return provider_id


def create_attempt(db: Session, user: User, reference: UUID) -> KycAttempt:
    request = {"reference": str(reference)}
    if settings.BYTID_REDIRECT_URL:
        request["redirect_url"] = settings.BYTID_REDIRECT_URL
    result = provider_request("POST", "", json=request)
    provider_id = validate_result(result, reference)
    url = result.get("url")
    try:
        parts = urlsplit(url) if isinstance(url, str) else None
    except ValueError:
        parts = None
    if (
        result.get("status") != "pending"
        or not parts
        or parts.scheme != "https"
        or not parts.hostname
        or parts.username is not None
        or not parts.fragment
    ):
        raise HTTPException(502, "BytID returned an invalid verification link.")
    attempt = KycAttempt(
        id=reference,
        user_id=user.id,
        provider_id=provider_id,
        environment=settings.BYTID_ENVIRONMENT,
        status="pending",
        verification_url=url,
    )
    db.add(attempt)
    db.commit()
    return attempt


def reconcile_attempt(attempt: KycAttempt, *, completion_expected: bool = False) -> None:
    if attempt.status not in ("pending", "approved"):
        return
    result = provider_request("GET", f"/{attempt.provider_id}")
    if validate_result(result, attempt.id) != attempt.provider_id:
        raise HTTPException(502, "BytID returned a different request ID.")

    provider_status = result.get("status")
    outcome = result.get("outcome")
    if provider_status == "completed" and outcome == "verified":
        attempt.status = "approved"
    elif provider_status == "completed" and outcome in (
        "face_mismatch", "face_unavailable", "not_found", "liveness_failed",
        "error", "document_rejected", "document_mismatch",
    ):
        attempt.status = "rejected"
    elif provider_status in ("expired", "revoked", "rejected"):
        attempt.status = provider_status
    elif attempt.status == "pending" and not completion_expected and provider_status in ("pending", "in_progress") and outcome is None:
        return
    else:
        raise HTTPException(502, "BytID has not returned a usable verification status.")

    attempt.verification_url = None


def valid_webhook_signature(body: bytes, signature: str | None) -> bool:
    secret = settings.BYTID_WEBHOOK_SECRET
    if not secret or not signature or not signature.isascii():
        return False
    try:
        values = dict(pair.split("=", 1) for pair in signature.split(","))
        timestamp = values["t"]
        digest = values["v1"]
        if not timestamp.isdecimal() or abs(time.time() - int(timestamp)) > 300:
            return False
    except (ValueError, KeyError):
        return False
    expected = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256)
    return hmac.compare_digest(expected.hexdigest(), digest)
