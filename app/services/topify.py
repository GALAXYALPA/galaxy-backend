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

    def reserve(self, *, email, name, phone, business_id, bank_code=None, bank_codes=None,
                identity_type=None, identity_number=None):
        selected = bank_codes if bank_codes is not None else [bank_code]
        if not selected or any(code not in {"20946", "30901", "20897"} for code in selected):
            raise ValueError("Topify bank or identity requirements are not satisfied.")
        # Topify documents identity fields as optional for reserve. If a caller
        # supplies them, require a complete and well-formed pair. Merchant-side
        # entitlement is still enforced by Topify and is never inferred here.
        if (identity_type is None) != (identity_number is None):
            raise ValueError("Both Topify identity fields must be supplied together.")
        if identity_type is not None and (
            identity_type not in {"bvn", "nin"} or not re.fullmatch(r"[0-9]{11}", identity_number or "")
        ):
            raise ValueError("Topify identity details are invalid.")
        payload = {"email": email, "name": name, "phoneNumber": phone,
                   "businessId": business_id, "bankCode": selected}
        if identity_type is not None:
            payload.update(identity_document_type=identity_type, identity_number=identity_number)
        return self.request("POST", "virtual-accounts/reserve", payload)

    def connectivity_probe(self) -> dict:
        """Read-only sandbox API probe. Never returns provider response bodies."""
        key = settings.TOPIFY_SECRET_KEY.get_secret_value()
        if not settings.TOPIFY_SANDBOX_ENABLED or not key.startswith("sk_test_"):
            return {"connectivity": "not_probed", "reason": "sandbox_credentials_unavailable"}
        # A synthetic reference is used only with the documented GET verification
        # endpoint. No customer, account or payment is created by this probe.
        try:
            with httpx.Client(timeout=settings.TOPIFY_TIMEOUT_SECONDS, follow_redirects=False,
                              trust_env=False, transport=self.transport) as client:
                response = client.get(
                    ORIGIN + "/api/v1/transactions/verify/ALPA-READONLY-CONNECTIVITY-PROBE",
                    headers={"Authorization": f"Bearer {key}"},
                )
            if 200 <= response.status_code < 300:
                return {"connectivity": "reachable", "credential_acceptance": "accepted"}
            if response.status_code in (401, 403):
                return {"connectivity": "reachable", "credential_acceptance": "rejected_or_unentitled"}
            if 400 <= response.status_code < 500:
                return {"connectivity": "reachable", "credential_acceptance": "not_confirmed"}
            return {"connectivity": "unavailable", "credential_acceptance": "not_confirmed"}
        except httpx.HTTPError:
            return {"connectivity": "unavailable", "credential_acceptance": "not_confirmed"}

    def customer_accounts(self, code):
        return self.request("GET", "virtual-accounts/customer/" + self.encoded(code))

    def verify(self, reference):
        return self.request("GET", "transactions/verify/" + self.encoded(reference))

    @staticmethod
    def encoded(identifier):
        if not IDENTIFIER.fullmatch(identifier):
            raise ValueError("Invalid Topify identifier.")
        return quote(identifier, safe="")
