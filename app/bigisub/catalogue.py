"""Versioned utility product identifiers and recipient requirements."""
import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


Code = Annotated[str, StringConstraints(pattern=r"^[A-Za-z0-9_-]{1,80}$")]
Service = Literal["airtime", "data", "electricity", "cable", "exam", "recharge", "smile", "betting"]
NETWORKS = {1: "MTN", 2: "Glo", 3: "Airtel", 4: "9Mobile"}
IDENTIFIERS = {
    "airtime": {"network"}, "data": {"network", "plan"},
    "electricity": {"code", "meter_type"}, "cable": {"code", "variation_code"},
    "exam": {"code"}, "recharge": {"plan"}, "smile": {"plan"},
    "betting": {"code"},
}
AMOUNT_SERVICES = {"airtime", "electricity", "cable", "betting"}
RECIPIENTS = {
    "airtime": ("Phone number", r"0[0-9]{10}"), "data": ("Phone number", r"0[0-9]{10}"),
    "electricity": ("Meter number", r"[0-9]{10,15}"), "cable": ("Smartcard or IUC number", r"[A-Za-z0-9]{8,32}"),
    "exam": ("Voucher order", r"voucher"), "recharge": ("Voucher order", r"voucher"),
    "smile": ("Smile account ID", r"[A-Za-z0-9]{5,32}"), "betting": ("Betting customer ID", r"[A-Za-z0-9_-]{4,64}"),
}
VERIFY_CUSTOMER = {"electricity", "cable", "smile", "betting"}


class UtilityProduct(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    service: Service
    label: Annotated[str, StringConstraints(strip_whitespace=True, min_length=2, max_length=100)]
    network: int | None = None
    plan: Annotated[int, Field(ge=1, le=2**31 - 1)] | None = None
    code: Code | None = None
    variation_code: Code | None = None
    product_code: Code | None = None
    meter_type: Literal["prepaid", "postpaid"] | None = None
    provider_fee_kobo: int = Field(default=0, ge=0, le=10**12)

    @model_validator(mode="after")
    def identifiers(self):
        supplied = {name for name in ("network", "plan", "code", "meter_type", "variation_code") if getattr(self, name) is not None}
        if supplied != IDENTIFIERS[self.service]:
            raise ValueError("Supply exactly the documented identifiers for this service.")
        if self.product_code is not None and self.service != "betting":
            raise ValueError("Product code applies only to betting.")
        if self.network is not None and self.network not in NETWORKS:
            raise ValueError("Unsupported mobile network.")
        if self.service == "cable" and self.code not in {"dstv", "gotv", "startimes", "showmax"}:
            raise ValueError("Unsupported cable provider.")
        if self.service == "exam" and self.code not in {"WAEC", "NECO", "NABTEB"}:
            raise ValueError("Unsupported examination type.")
        return self

    def accepts_recipient(self, recipient: str) -> bool:
        return re.fullmatch(RECIPIENTS[self.service][1], recipient) is not None

    def public(self) -> dict:
        return {
            "service": self.service, "label": self.label, "recipient_label": RECIPIENTS[self.service][0],
            "recipient_required": self.service not in {"exam", "recharge"},
            "customer_validation": self.service in VERIFY_CUSTOMER,
        }
