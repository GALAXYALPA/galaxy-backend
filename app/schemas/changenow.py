from decimal import Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field


Flow = Literal["standard", "fixed-rate"]
Amount = Annotated[Decimal, Field(gt=0, max_digits=30, decimal_places=18, lt=Decimal("1e12"))]
AssetCode = Annotated[str, Field(min_length=1, max_length=50)]
Address = Annotated[str, Field(min_length=1, max_length=500)]
Memo = Annotated[str, Field(min_length=1, max_length=255)]


class ChangeNOWQuoteRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_currency: AssetCode
    to_currency: AssetCode
    from_network: AssetCode | None = None
    to_network: AssetCode | None = None
    from_amount: Amount
    flow: Flow = "standard"


class ChangeNOWExchangeCreate(ChangeNOWQuoteRequest):
    address: Address
    extra_id: Memo | None = None
    refund_address: Address | None = None
    refund_extra_id: Memo | None = None
    exchange_type: Literal["direct"] = "direct"
    quote_token: str | None = Field(default=None, max_length=4096)
    rate_id: str | None = Field(default=None, min_length=1, max_length=255)


class ChangeNOWAddressRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    currency: AssetCode
    network: AssetCode
    address: Address
    extra_id: Memo | None = None


class ChangeNOWPairValidationResponse(BaseModel):
    valid: bool
    from_currency: str
    to_currency: str
    from_network: str
    to_network: str


class ChangeNOWExchangeResponse(BaseModel):
    id: str
    provider: str
    provider_transaction_id: str | None
    from_currency: str
    to_currency: str
    from_network: str | None
    to_network: str | None
    from_amount: Decimal
    to_amount: Decimal | None
    destination_address: str
    destination_extra_id: str | None
    refund_address: str | None
    refund_extra_id: str | None
    deposit_address: str | None
    deposit_extra_id: str | None
    deposit_memo_required: bool | None
    deposit_valid_until: str | None
    status: str
    compliance_required: bool
    provider_tracking_url: str | None
    flow: str | None
    rate_id: str | None
    payin_hash: str | None
    payout_hash: str | None
    refund_hash: str | None
    checked_at: str | None
    created_at: str
    updated_at: str
