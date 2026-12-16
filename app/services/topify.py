"""Topify Gateway sandbox transport for the documented merchant API."""
import hashlib
import hmac
import re
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from app.core.config import settings

ORIGIN = "https://apipay.topify.ng"
IDENTIFIER = re.compile(r"[A-Za-z0-9._-]{1,120}")


def valid_signature(body: bytes, supplied: str | None) -> bool:
    secret = settings.TOPIFY_WEBHOOK_SECRET.get_secret_value()
    if not secret or supplied is None or not re.fullmatch(r"[a-f0-9]{128}", supplied):
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha512).hexdigest()
    return hmac.compare_digest(expected, supplied)


class TopifyClient:
    def __init__(self, transport=None):
        self.transport = transport

    def request(self, method, path, payload=None):
        key = settings.TOPIFY_SECRET_KEY.get_secret_value()
        if not settings.TOPIFY_SANDBOX_ENABLED or not key.startswith("sk_test_"):
            raise HTTPException(503, "Topify sandbox is unavailable.")
        # Retry readback once on transport failure. A lost POST response requires reconciliation.
        for attempt in range(2 if method == "GET" else 1):
            try:
                with httpx.Client(timeout=settings.TOPIFY_TIMEOUT_SECONDS, follow_redirects=False,
                                  trust_env=False, transport=self.transport) as client:
                    response = client.request(method, ORIGIN + "/api/v1/" + path,
                                              headers={"Authorization": f"Bearer {key}"}, json=payload)
                response.raise_for_status()
                value = response.json()
                if not isinstance(value, dict) or value.get("status") is not True or "data" not in value:
                    raise ValueError
                return value["data"]
            except httpx.TransportError:
                if attempt == 0 and method == "GET":
                    continue
            except (httpx.HTTPStatusError, ValueError):
                break
        raise HTTPException(502, "Topify could not confirm this operation.")

    def create_customer(self, email, name, phone):
        return self.request("POST", "customers", {"email": email, "name": name, "phone": phone})

    def reserve(self, *, email, name, phone, business_id, bank_code, identity_type=None, identity_number=None):
        if bank_code not in {"20946", "30901", "20897"} or (
            bank_code == "20946" and (
                identity_type not in {"bvn", "nin"} or not re.fullmatch(r"[0-9]{11}", identity_number or "")
            )
        ):
            raise ValueError("Topify bank or identity requirements are not satisfied.")
        payload = {"email": email, "name": name, "phoneNumber": phone,
                   "businessId": business_id, "bankCode": [bank_code]}
        if bank_code == "20946":
            payload.update(identity_document_type=identity_type, identity_number=identity_number)
        return self.request("POST", "virtual-accounts/reserve", payload)

    def customer_accounts(self, code):
        return self.request("GET", "virtual-accounts/customer/" + self.encoded(code))

    def verify(self, reference):
        return self.request("GET", "transactions/verify/" + self.encoded(reference))

    @staticmethod
    def encoded(identifier):
        if not IDENTIFIER.fullmatch(identifier):
            raise ValueError("Invalid Topify identifier.")
        return quote(identifier, safe="")
