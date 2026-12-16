import hashlib
import json
from datetime import datetime, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.bytid import has_approved_kyc, lock_user
from app.changenow.client import ProviderError
from app.changenow.quotes import read_quote
from app.changenow.service import (
    ChangeNOWService, FUNDING_STATES, KNOWN_STATES, PROVIDER_ID, REVIEW_STATES, TERMINAL_STATES,
    amount_or_none, amount_text, bounded_text, code, enforce_limits, provider_datetime,
)
from app.core.config import settings
from app.models.crypto_exchange import CryptoExchange
from app.models.user import User
from app.schemas.changenow import ChangeNOWExchangeCreate


def fingerprint(values: dict) -> str:
    return hashlib.sha256(json.dumps(values, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def normalized_amount_request(payload: ChangeNOWExchangeCreate) -> dict:
    return {
        "from_currency": code(payload.from_currency), "to_currency": code(payload.to_currency),
        "from_network": code(payload.from_network) if payload.from_network is not None else None,
        "to_network": code(payload.to_network) if payload.to_network is not None else None,
        "from_amount": amount_text(payload.from_amount), "flow": payload.flow,
        "address": payload.address, "extra_id": payload.extra_id,
        "refund_address": payload.refund_address, "refund_extra_id": payload.refund_extra_id,
    }


def create_exchange(
    db: Session, user: User, payload: ChangeNOWExchangeCreate, key: str,
) -> tuple[CryptoExchange, bool]:
    if not lock_user(db, user.id) or not has_approved_kyc(db, user.id):
        raise HTTPException(403, "Approved KYC is required.")
    fields = normalized_amount_request(payload)
    request_hash = fingerprint({**fields, "rate_id": payload.rate_id, "quote_token": payload.quote_token})
    existing = db.scalar(select(CryptoExchange).where(
        CryptoExchange.user_id == user.id, CryptoExchange.idempotency_key == key,
    ))
    if existing is not None:
        if existing.request_fingerprint != request_hash:
            raise HTTPException(409, "Idempotency key already used for a different exchange.")
        return existing, False
    if not settings.CHANGENOW_LIVE_ENABLED:
        raise HTTPException(503, "Live ChangeNOW exchange creation is disabled.")

    service = ChangeNOWService()
    pair = service.validate_currency_pair(
        from_currency=fields["from_currency"], to_currency=fields["to_currency"],
        from_network=fields["from_network"], to_network=fields["to_network"], flow=payload.flow,
    )
    params = service.pair_params(pair, payload.flow)
    intent_hash = fingerprint({**fields, "from_network": params["fromNetwork"], "to_network": params["toNetwork"]})
    duplicate = db.scalar(select(CryptoExchange).where(
        CryptoExchange.user_id == user.id, CryptoExchange.intent_fingerprint == intent_hash,
        CryptoExchange.status.not_in(TERMINAL_STATES | {"creation_blocked"}),
    ).limit(1))
    if duplicate is not None:
        raise HTTPException(409, {"message": "An equivalent exchange is already active.",
                                  "exchange_id": str(duplicate.id)})

    enforce_limits(payload.from_amount, *service.limits(params))
    if not service.validate_address(pair["to"], payload.address, payload.extra_id)["valid"]:
        raise HTTPException(422, "ChangeNOW rejected the payout address.")
    if payload.refund_address and not service.validate_address(
        pair["from"], payload.refund_address, payload.refund_extra_id,
    )["valid"]:
        raise HTTPException(422, "ChangeNOW rejected the refund address.")
    if payload.refund_extra_id and not payload.refund_address:
        raise HTTPException(422, "A refund memo requires a refund address.")

    rate, reviewed_amount = read_quote(payload.quote_token, user.id, params, payload.from_amount)
    if payload.rate_id is not None and payload.rate_id != rate:
        raise HTTPException(422, "Rate ID does not match the reviewed quote.")
    expected = reviewed_amount
    if payload.flow == "standard":
        expected = service.quote(params, payload.from_amount)["to_amount"]
        if expected != reviewed_amount:
            raise HTTPException(409, "The estimated receiving amount changed. Review a new quote.")

    exchange = CryptoExchange(
        id=uuid4(), user_id=user.id, provider="changenow", status="creation_unknown",
        from_currency=params["fromCurrency"], to_currency=params["toCurrency"],
        from_network=params["fromNetwork"], to_network=params["toNetwork"],
        from_amount=payload.from_amount, to_amount=expected, flow=payload.flow,
        destination_address=payload.address, destination_extra_id=payload.extra_id,
        refund_address=payload.refund_address, refund_extra_id=payload.refund_extra_id,
        payin_memo_required=pair["from"]["hasExternalId"], rate_id=rate, idempotency_key=key,
        request_fingerprint=request_hash, intent_fingerprint=intent_hash,
    )
    db.add(exchange)
    # Recovering a committed intent never sends a second non-idempotent provider POST.
    db.commit()
    active = lock_user(db, user.id)
    db.refresh(exchange, with_for_update=True)
    if exchange.status != "creation_unknown" or exchange.provider_transaction_id:
        return exchange, True
    if not active or not has_approved_kyc(db, user.id) or not settings.CHANGENOW_LIVE_ENABLED:
        exchange.status = "creation_blocked"
        db.commit()
        return exchange, True

    if payload.quote_token:
        try:
            read_quote(payload.quote_token, user.id, params, payload.from_amount)
        except HTTPException:
            exchange.status = "creation_blocked"
            db.commit()
            return exchange, True
    body = {**params, "fromAmount": amount_text(payload.from_amount), "type": "direct", "address": payload.address}
    for name, value in (
        ("extraId", payload.extra_id), ("refundAddress", payload.refund_address),
        ("refundExtraId", payload.refund_extra_id), ("rateId", rate),
    ):
        if value is not None:
            body[name] = value
    if settings.CHANGENOW_PARTNER_PAYLOAD_ENABLED:
        body["payload"] = {"alpaExchangeId": str(exchange.id)}
    try:
        data = service.create_exchange(body)
        bind_provider_exchange(exchange, data)
    except (ProviderError, HTTPException):
        db.rollback()
        return db.get(CryptoExchange, exchange.id), True
    db.commit()
    return exchange, True


def bind_provider_exchange(exchange: CryptoExchange, data: dict, *, recovering: bool = False) -> None:
    if not isinstance(data, dict):
        raise HTTPException(502, "Invalid ChangeNOW exchange response.")
    identifier = data.get("id")
    status = data.get("status", "waiting")
    source_value = (data.get("expectedAmountFrom") or data.get("amountFrom")) if recovering else data.get("fromAmount")
    amount = amount_or_none(source_value)
    payout_value = (data.get("amountTo") or data.get("expectedAmountTo")) if recovering else data.get("toAmount")
    payout = amount_or_none(payout_value)
    address = bounded_text(data.get("payinAddress"), 500)
    if address and (not address.isascii() or any(c.isspace() for c in address)):
        address = None
    memo = bounded_text(data.get("payinExtraId"), 255)
    until = provider_datetime(data.get("validUntil"))
    destination_matches = (
        data.get("payoutAddress") == exchange.destination_address
        and (data.get("payoutExtraId") or None) == exchange.destination_extra_id
        and (data.get("refundAddress") or None) == exchange.refund_address
        and (data.get("refundExtraId") or None) == exchange.refund_extra_id
    )
    if (
        not isinstance(identifier, str) or not PROVIDER_ID.fullmatch(identifier)
        or not isinstance(status, str) or status not in KNOWN_STATES
        or any(data.get(key) != value for key, value in (
            ("fromCurrency", exchange.from_currency), ("toCurrency", exchange.to_currency),
            ("fromNetwork", exchange.from_network), ("toNetwork", exchange.to_network),
        ))
        or not destination_matches or amount != exchange.from_amount
        or (not recovering and (data.get("flow") != exchange.flow or data.get("type") != "direct" or not payout))
        or (not recovering and exchange.flow == "fixed-rate" and payout != exchange.to_amount)
        or (status in FUNDING_STATES and (
            not address or (exchange.payin_memo_required and not memo)
            or (exchange.flow == "fixed-rate" and not until)
        ))
    ):
        raise HTTPException(502, "ChangeNOW returned mismatched exchange details.")
    exchange.provider_transaction_id = identifier
    exchange.status = status
    if payout is not None:
        exchange.to_amount = payout
    exchange.deposit_address = address
    exchange.deposit_extra_id = memo
    exchange.deposit_valid_until = until
    exchange.provider_updated_at = provider_datetime(data.get("updatedAt"))
    exchange.checked_at = datetime.now(timezone.utc)
