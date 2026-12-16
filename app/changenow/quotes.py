import hashlib
import hmac
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

import jwt
from fastapi import HTTPException

from app.changenow.service import amount_or_none, amount_text
from app.core.config import settings


AUDIENCE = "alpa-changenow-quote"


def quote_key() -> bytes:
    return hmac.new(settings.SECRET_KEY.encode(), AUDIENCE.encode(), hashlib.sha256).digest()


def issue_quote(user_id: UUID, params: dict, amount: Decimal, quote: dict) -> str:
    fixed = params["flow"] == "fixed-rate"
    now = datetime.now(timezone.utc)
    expires = quote["valid_until"] if fixed else now + timedelta(minutes=5)
    if not expires or expires <= now or (fixed and not quote["rate_id"]):
        raise HTTPException(502, "ChangeNOW did not issue a usable fixed-rate quote.")
    return jwt.encode({
        "aud": AUDIENCE, "exp": expires, "uid": str(user_id), "pair": params,
        "amount": amount_text(amount), "rate": quote["rate_id"] if fixed else None, "payout": amount_text(quote["to_amount"]),
    }, quote_key(), algorithm="HS256")


def read_quote(token: str | None, user_id: UUID, params: dict, amount: Decimal) -> tuple[str | None, Decimal]:
    try:
        info = jwt.decode(
            token or "", quote_key(), algorithms=["HS256"], audience=AUDIENCE, options={"require": ["exp", "aud"]},
        )
    except jwt.InvalidTokenError:
        raise HTTPException(422, "A current exchange quote is required.") from None
    payout = amount_or_none(info.get("payout"))
    rate = info.get("rate")
    fixed = params["flow"] == "fixed-rate"
    if (
        info.get("uid") != str(user_id) or info.get("pair") != params
        or info.get("amount") != amount_text(amount) or not payout
        or (fixed and (not isinstance(rate, str) or not 0 < len(rate) <= 255))
        or (not fixed and rate is not None)
    ):
        raise HTTPException(422, "Quote does not match the exchange.")
    return rate, payout
