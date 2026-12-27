import hashlib
import hmac
import logging
import re
import time

import httpx
from fastapi import HTTPException

from app.core.config import settings


logger = logging.getLogger(__name__)


class PaystackDefinitiveRejection(Exception):
    """A structured Paystack 4xx response proving this request was rejected."""

    def __init__(self, status_code: int):
        self.status_code = status_code
        super().__init__("Paystack definitively rejected the request.")


REFERENCE = re.compile(r"[A-Za-z0-9][A-Za-z0-9.=-]{0,99}")
CUSTOMER_CODE = re.compile(r"CUS_[A-Za-z0-9]{1,90}")


def mode() -> str:
    key = settings.PAYSTACK_SECRET_KEY.get_secret_value()
    if key.startswith("sk_live_"):
        return "live"
    if key.startswith("sk_test_"):
        return "test"
    raise HTTPException(503, "Paystack is not configured.")


def enabled() -> str:
    if not settings.PAYSTACK_ENABLED:
        raise HTTPException(503, "Paystack is disabled.")
    current = mode()
    if current == "live" and not settings.PAYSTACK_LIVE_ENABLED:
        raise HTTPException(503, "Live Paystack operations are disabled.")
    return current


def connectivity_probe(transport=None) -> dict:
    """Read-only sandbox connectivity check; never creates payment resources."""
    key = settings.PAYSTACK_SECRET_KEY.get_secret_value()
    if not key.startswith("sk_test_"):
        return {"connectivity": "not_probed", "credential_acceptance": "test_credentials_unavailable"}
    if settings.PAYSTACK_BASE_URL.rstrip("/") != "https://api.paystack.co":
        return {"connectivity": "not_probed", "credential_acceptance": "provider_origin_invalid"}
    try:
        with httpx.Client(timeout=httpx.Timeout(8, connect=3), follow_redirects=False,
                          trust_env=False, transport=transport) as client:
            response = client.get(
                "https://api.paystack.co/bank?country=nigeria&perPage=1",
                headers={"Authorization": "Bearer " + key},
            )
        if 200 <= response.status_code < 300:
            payload = response.json()
            accepted = isinstance(payload, dict) and payload.get("status") is True
            return {"connectivity": "reachable",
                    "credential_acceptance": "accepted" if accepted else "not_confirmed"}
        if 400 <= response.status_code < 500:
            return {"connectivity": "reachable",
                    "credential_acceptance": "rejected_or_unentitled" if response.status_code in (401, 403)
                    else "not_confirmed"}
    except (httpx.HTTPError, ValueError):
        pass
    return {"connectivity": "unavailable", "credential_acceptance": "not_confirmed"}


def api(
    method: str, path: str, *, missing_ok: bool = False, envelope: bool = False,
    invalid_account: bool = False, retry_safe: bool = False, definitive_rejection: bool = False, **kwargs,
):
    enabled()
    if settings.PAYSTACK_BASE_URL.rstrip("/") != "https://api.paystack.co":
        raise HTTPException(503, "Invalid Paystack API origin.")
    operation = "bank_directory" if path == "/bank" else "bank_resolution" if path == "/bank/resolve" else "provider_request"
    result = None
    attempts = 3 if retry_safe and method.upper() == "GET" else 1
    for attempt in range(attempts):
        try:
            result = httpx.request(
                method, "https://api.paystack.co" + path,
                headers={"Authorization": "Bearer " + settings.PAYSTACK_SECRET_KEY.get_secret_value()},
                timeout=httpx.Timeout(8, connect=3), trust_env=False, **kwargs,
            )
        except httpx.TransportError as exc:
            if attempt + 1 < attempts:
                time.sleep(0.1 * (2 ** attempt))
                continue
            logger.warning("Paystack request failed: operation=%s error_type=%s", operation, type(exc).__name__)
            raise HTTPException(502, "Paystack could not confirm the request.") from None
        if result.status_code in {500, 502, 503, 504} and attempt + 1 < attempts:
            logger.warning(
                "Paystack request temporarily unavailable: operation=%s status=%s attempt=%s",
                operation,
                result.status_code,
                attempt + 1,
            )
            time.sleep(0.1 * (2 ** attempt))
            continue
        break
    if result is None:
        raise HTTPException(502, "Paystack could not confirm the request.")
    if result.status_code == 404 and missing_ok:
        return None
    if definitive_rejection and 400 <= result.status_code < 500:
        try:
            rejected = result.json()
        except ValueError:
            rejected = None
        if isinstance(rejected, dict) and rejected.get("status") is False:
            logger.info("Paystack request definitively rejected: operation=%s status=%s", operation,
                        result.status_code)
            raise PaystackDefinitiveRejection(result.status_code)
    if invalid_account and result.status_code in (400, 422):
        raise HTTPException(422, "Paystack could not resolve this bank account.")
    try:
        result.raise_for_status()
    except httpx.HTTPStatusError as exc:
        logger.warning("Paystack request rejected: operation=%s status=%s", operation, exc.response.status_code)
        raise HTTPException(502, "Paystack could not confirm the request.") from None
    try:
        response = result.json()
    except ValueError as exc:
        logger.warning("Paystack response invalid: operation=%s error_type=%s", operation, type(exc).__name__)
        raise HTTPException(502, "Paystack could not confirm the request.") from None
    if isinstance(response, dict) and response.get("status") is True:
        return response if envelope else response.get("data", {})
    logger.warning("Paystack response rejected: operation=%s status=%s reason=invalid_envelope", operation, result.status_code)
    raise HTTPException(502, "Paystack could not confirm the request.")


def valid_signature(body: bytes, legacy: str | None, signed: str | None) -> bool:
    secret = settings.PAYSTACK_WEBHOOK_SECRET.get_secret_value()
    if secret:
        if not secret.startswith("whsec_") or not signed or not signed.isascii() or len(signed) > 4096:
            return False
        fields = [part.strip().split("=", 1) for part in signed.split(",")]
        timestamps = [value for key, value in (field for field in fields if len(field) == 2) if key == "t"]
        if len(timestamps) != 1 or not re.fullmatch(r"[0-9]{1,12}", timestamps[0]):
            return False
        timestamp = timestamps[0]
        if abs(time.time() - int(timestamp)) > 300:
            return False
        wanted = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha512).hexdigest()
        return any(
            hmac.compare_digest(wanted, match.group(1))
            for name, value in (field for field in fields if len(field) == 2)
            if name == "v1" and (match := re.fullmatch(r"whk_[A-Za-z0-9_-]+:([a-f0-9]{128})", value))
        )
    if not legacy or not re.fullmatch(r"[a-f0-9]{128}", legacy):
        return False
    mode()
    key = settings.PAYSTACK_SECRET_KEY.get_secret_value()
    return hmac.compare_digest(hmac.new(key.encode(), body, hashlib.sha512).hexdigest(), legacy)
