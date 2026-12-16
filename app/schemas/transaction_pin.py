from pydantic import BaseModel, Field, field_validator


class SetTransactionPinRequest(BaseModel):
    pin: str = Field(
        ...,
        min_length=4,
        max_length=4,
        description="4-digit transaction PIN",
    )

    current_pin: str | None = Field(default=None, min_length=4, max_length=4)

    @field_validator("pin", "current_pin")
    @classmethod
    def validate_pin(cls, value: str | None) -> str | None:
        if value is not None and not (value.isascii() and value.isdigit()):
            raise ValueError("Transaction PIN must contain exactly 4 digits.")

        return value


class TransactionPinResponse(BaseModel):
    message: str
    pin_set: bool