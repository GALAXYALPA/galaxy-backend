"""Configured referral terms. Defaults are an inactive draft."""
from datetime import datetime
from typing import Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class ServiceRate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    bps: int = Field(0, ge=0, le=10000)
    fixed_kobo: int = Field(0, ge=0, le=10**9)


class ReferralTerms(BaseModel):
    model_config = ConfigDict(extra="forbid")
    enabled: bool = False
    first_kobo: int = Field(10000, ge=0, le=10**9, strict=True)
    minimum_kobo: int = Field(100000, ge=1, le=10**12, strict=True)
    maximum_kobo: int = Field(50000, ge=1, le=10**9, strict=True)
    daily_kobo: int = Field(100000, ge=1, le=10**12, strict=True)
    monthly_kobo: int = Field(1000000, ge=1, le=10**12, strict=True)
    budget_kobo: int = Field(0, ge=0, le=10**15, strict=True)
    budget_evidence: str | None = Field(None, pattern=r"^[A-Za-z0-9._:/-]{5,100}$")
    minimum_transfer_kobo: int = Field(100000, ge=1, le=10**12, strict=True)
    profit_bps: int = Field(3000, ge=0, le=3000, strict=True)
    hold_hours: int = Field(24, ge=1, le=720, strict=True)
    stack: bool = False
    start: AwareDatetime | None = None
    end: AwareDatetime | None = None
    services: dict[Literal["airtime", "data", "cable", "electricity", "smile", "recharge", "exam", "betting"], ServiceRate] = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_campaign(self):
        if self.enabled and (not self.start or not self.end or self.start >= self.end
                             or (self.first_kobo and (self.budget_kobo < self.first_kobo or not self.budget_evidence))):
            raise ValueError("Activation requires campaign dates and a budget covering the promotional bonus.")
        return self

    def active(self, moment: datetime) -> bool:
        return bool(self.enabled and self.start <= moment < self.end)
