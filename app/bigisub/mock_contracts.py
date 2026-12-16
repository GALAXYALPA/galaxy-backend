"""Exercise documented Bigisub requests using an in-process transport only."""
from dataclasses import dataclass
import re

import httpx

from app.bigisub.errors import ProviderUncertain


@dataclass(frozen=True)
class Contract:
    purchase: str
    fields: tuple[str, ...]
    catalogue: str | None = None
    validation: str | None = None
    validation_fields: tuple[str, ...] = ()
    merchant_pin_field: str = "pin"


CONTRACTS = {
    "airtime": Contract("/vtu/airtime/purchase/", ("network", "phone_number", "amount", "airtime_type")),
    "data": Contract("/vtu/data/purchase/", ("network", "plan", "phone_number"), "/vtu/data/plans/"),
    "electricity": Contract(
        "/bills/electricity/pay/", ("company", "meter_no", "meter_type", "phone_number", "amount", "Customer_name"),
        "/bills/electricity/providers/", "/bills/electricity/verify/", ("company", "meter_no", "meter_type"),
    ),
    "cable": Contract(
        "/vtu/cable/purchase/", ("cable_type", "card_no", "phone_number", "amount", "Customer"),
        "/vtu/cable/plans/", "/vtu/cable/verify/", ("cable_name", "card_no"),
    ),
    "exam": Contract(
        "/bills/result-checker/purchase/", ("exam", "quantity"),
        "/bills/result-checker/prices/", merchant_pin_field="pin_code",
    ),
    "recharge": Contract(
        "/vtu/recharge-pin/purchase/", ("plan", "quantity", "name_on_card"), "/vtu/recharge-pin/plans/",
    ),
    "smile": Contract(
        "/isp/smile/topup/", ("plan", "phone_number", "email", "account_id"), "/isp/smile/plans/",
        "/isp/smile/verify/", ("account_id",),
    ),
    "betting": Contract(
        "/betting/fund/", ("biller_code", "customer_id", "customer_name", "amount", "validation_reference"),
        "/betting/billers/", "/betting/validate/", ("biller_code", "customer_id"), "pin_code",
    ),
}
REFERENCE = re.compile(r"[a-zA-Z0-9._:-]{1,120}")


class MockBigisubContracts:
    def __init__(self, transport: httpx.MockTransport):
        if type(transport) is not httpx.MockTransport:
            raise TypeError("Bigisub contract exercises require an in-process mock transport.")
        self.transport = transport

    def _request(self, method: str, path: str, payload=None):
        try:
            with httpx.Client(base_url="https://api.bigisub.ng/api/v2/", transport=self.transport,
                              follow_redirects=False, trust_env=False) as client:
                response = client.request(method, path.lstrip("/"), json=payload)
                response.raise_for_status()
                envelope = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise ProviderUncertain() from exc
        if not isinstance(envelope, dict) or envelope.get("success") is not True:
            raise ProviderUncertain()
        return envelope.get("data")

    def discover(self, service: str):
        path = CONTRACTS[service].catalogue
        if path is None:
            raise ValueError("This service has no provider catalogue endpoint.")
        return self._request("GET", path)

    def validate(self, service: str, fields: dict) -> dict:
        contract = CONTRACTS[service]
        if contract.validation is None:
            raise ValueError("This service has no provider recipient validation endpoint.")
        evidence = self._request("POST", contract.validation, self._fields(fields, contract.validation_fields))
        if not isinstance(evidence, dict):
            raise ProviderUncertain()
        return evidence

    def submit(self, service: str, fields: dict, *, merchant_pin: str) -> str:
        contract = CONTRACTS[service]
        if not re.fullmatch(r"[0-9]{4}", merchant_pin):
            raise ValueError("A configured merchant PIN is required.")
        payload = self._fields(fields, contract.fields)
        payload[contract.merchant_pin_field] = merchant_pin
        data = self._request("POST", contract.purchase, payload)
        reference = data.get("transaction_id") if isinstance(data, dict) else None
        if not isinstance(reference, str) or not REFERENCE.fullmatch(reference):
            raise ProviderUncertain()
        return reference

    def lookup(self, reference: str) -> dict:
        if not REFERENCE.fullmatch(reference):
            raise ValueError("Invalid provider transaction reference.")
        data = self._request("GET", f"/anubis/transactions/{reference}/")
        if not isinstance(data, dict) or data.get("tranx_id") != reference or not isinstance(data.get("status"), str):
            raise ProviderUncertain()
        return data

    @staticmethod
    def _fields(fields: dict, required: tuple[str, ...]) -> dict:
        if set(fields) != set(required) or any(type(value) not in (int, str) or value == "" for value in fields.values()):
            raise ValueError("Provider fields must match the service contract exactly.")
        return dict(fields)
