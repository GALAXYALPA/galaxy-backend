import json
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import HTTPException
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from app.changenow.client import ProviderError
from app.changenow.intents import bind_provider_exchange
from app.changenow.service import (
    ChangeNOWService, KNOWN_STATES, TERMINAL_STATES, amount_or_none, bounded_text, provider_datetime,
)
from app.models.crypto_exchange import CryptoExchange


def first_value(data: dict, *keys: str):
    return next((data[key] for key in keys if data.get(key) is not None), None)


def provider_status(identifier: str) -> dict:
    try:
        result = ChangeNOWService().get_exchange_status(identifier)
    except ProviderError:
        raise HTTPException(502, "Unable to verify this exchange with ChangeNOW.") from None
    if (
        not isinstance(result, dict) or result.get("id") != identifier
        or not isinstance(result.get("status"), str) or result["status"] not in KNOWN_STATES
    ):
        raise HTTPException(502, "ChangeNOW returned a mismatched exchange or unsupported status.")
    return result


def apply_status(exchange: CryptoExchange, result: dict, *, allow_correction: bool = False) -> bool:
    provider_time = provider_datetime(result.get("updatedAt"))
    exchange.checked_at = datetime.now(timezone.utc)
    exchange.reconcile_requested_at = None
    if (
        not allow_correction and provider_time and exchange.provider_updated_at
        and provider_time < exchange.provider_updated_at
    ):
        return False
    status = result["status"]
    service = ChangeNOWService()
    if not allow_correction and not service.is_valid_status_transition(exchange.status, status):
        return False
    expected = {
        "fromCurrency": exchange.from_currency, "toCurrency": exchange.to_currency,
        "fromNetwork": exchange.from_network, "toNetwork": exchange.to_network,
        "payoutAddress": exchange.destination_address, "payoutExtraId": exchange.destination_extra_id,
        "refundAddress": exchange.refund_address, "refundExtraId": exchange.refund_extra_id,
    }
    if exchange.idempotency_key and any(
        (result[key] or None) != value for key, value in expected.items() if key in result
    ):
        raise HTTPException(502, "ChangeNOW returned different exchange details.")

    changed = status != exchange.status
    exchange.status = status
    raw_amount = first_value(result, "amountTo", "toAmount", "expectedAmountTo", "amountReceive")
    if raw_amount is not None:
        amount = amount_or_none(raw_amount)
        if amount is None:
            raise HTTPException(502, "ChangeNOW returned an invalid amount.")
        exchange.to_amount = amount
    for field, key, limit in (
        ("deposit_address", "payinAddress", 500), ("deposit_extra_id", "payinExtraId", 255),
        ("payin_hash", "payinHash", 255), ("payout_hash", "payoutHash", 255), ("refund_hash", "refundHash", 255),
    ):
        value = bounded_text(result.get(key), limit)
        if value and (not exchange.idempotency_key or field not in ("deposit_address", "deposit_extra_id")
                      or getattr(exchange, field) in (None, value)):
            setattr(exchange, field, value)
    if until := provider_datetime(result.get("validUntil")):
        exchange.deposit_valid_until = until
    if provider_time:
        exchange.provider_updated_at = provider_time
    exchange.provider_response = json.dumps({
        "id": result["id"], "status": status, "updatedAt": provider_time.isoformat() if provider_time else None,
    }, sort_keys=True)
    return changed


def locked_exchange(db: Session, exchange_id: UUID) -> CryptoExchange:
    exchange = db.scalar(select(CryptoExchange).where(
        CryptoExchange.id == exchange_id, CryptoExchange.provider == "changenow",
    ).with_for_update().execution_options(populate_existing=True))
    if exchange is None:
        raise HTTPException(404, "ChangeNOW exchange not found.")
    return exchange


def reconcile_exchange(db: Session, exchange_id: UUID, *, allow_correction: bool = False) -> tuple[CryptoExchange, bool]:
    exchange = locked_exchange(db, exchange_id)
    if not exchange.provider_transaction_id:
        raise HTTPException(404, "ChangeNOW exchange has no confirmed provider ID.")
    data = provider_status(exchange.provider_transaction_id)
    return exchange, apply_status(exchange, data, allow_correction=allow_correction)


def recover_exchange(db: Session, exchange_id: UUID, identifier: str) -> CryptoExchange:
    exchange = locked_exchange(db, exchange_id)
    if exchange.status != "creation_unknown" or exchange.provider_transaction_id is not None:
        raise HTTPException(409, "Only an unconfirmed creation can be recovered.")
    current = db.scalar(select(CryptoExchange.id).where(CryptoExchange.provider_transaction_id == identifier))
    if current is not None:
        raise HTTPException(409, "This ChangeNOW ID is already mapped.")
    data = provider_status(identifier)
    payload = data.get("payload")
    if not isinstance(payload, dict) or payload.get("alpaExchangeId") != str(exchange.id):
        raise HTTPException(409, "Provider correlation does not identify this intent.")
    bind_provider_exchange(exchange, data, recovering=True)
    apply_status(exchange, data)
    return exchange


def reconcile_batch(db: Session, limit: int = 20) -> dict:
    now = datetime.now(timezone.utc)
    ancient = now - timedelta(days=36500)
    results = {"checked": 0, "deferred": 0}
    for _ in range(limit):
        exchange = db.scalar(select(CryptoExchange).where(
            CryptoExchange.provider == "changenow", CryptoExchange.provider_transaction_id.is_not(None),
            or_(
                CryptoExchange.reconcile_requested_at.is_not(None),
                CryptoExchange.status.not_in(TERMINAL_STATES),
            ),
            func.coalesce(CryptoExchange.checked_at, ancient) <= now - timedelta(minutes=1),
        ).order_by(CryptoExchange.reconcile_requested_at.asc().nulls_last(),
                   CryptoExchange.checked_at.asc().nulls_first(), CryptoExchange.id)
          .limit(1).with_for_update(skip_locked=True))
        if exchange is None:
            db.rollback()
            break
        try:
            with db.begin_nested():
                apply_status(exchange, provider_status(exchange.provider_transaction_id))
            results["checked"] += 1
        except HTTPException:
            exchange.checked_at = now
            results["deferred"] += 1
        db.commit()
    return results
