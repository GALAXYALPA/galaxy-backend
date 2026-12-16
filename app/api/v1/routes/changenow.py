import hashlib
import hmac
import json
import re
import time
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.auth.dependencies import get_current_user
from app.bytid import has_approved_kyc, require_approved_kyc
from app.changenow.intents import create_exchange as persist_exchange
from app.changenow.quotes import issue_quote
from app.changenow.reconciliation import first_value, reconcile_exchange
from app.changenow.service import (
    ChangeNOWService, FUNDING_STATES, PROVIDER_ID, REVIEW_STATES, amount_or_none, code, enforce_limits,
)
from app.core.config import settings
from app.database.database import get_db
from app.models.crypto_exchange import CryptoExchange
from app.models.user import User
from app.schemas.changenow import (
    AssetCode, ChangeNOWAddressRequest, ChangeNOWExchangeCreate, ChangeNOWExchangeResponse,
    ChangeNOWPairValidationResponse, ChangeNOWQuoteRequest, Flow,
)


router = APIRouter(prefix="/changenow", tags=["ChangeNOW"])


def _exchange_response(exchange: CryptoExchange, *, include_deposit_details: bool) -> ChangeNOWExchangeResponse:
    funding = (
        include_deposit_details and settings.CHANGENOW_LIVE_ENABLED
        and exchange.status in FUNDING_STATES
        and (not exchange.payin_memo_required or exchange.deposit_extra_id)
        and (exchange.deposit_valid_until is None or exchange.deposit_valid_until > datetime.now(timezone.utc))
    )
    identifier = exchange.provider_transaction_id
    return ChangeNOWExchangeResponse(
        id=str(exchange.id), provider=exchange.provider, provider_transaction_id=identifier,
        from_currency=exchange.from_currency, to_currency=exchange.to_currency,
        from_network=exchange.from_network, to_network=exchange.to_network,
        from_amount=exchange.from_amount, to_amount=exchange.to_amount,
        destination_address=exchange.destination_address, destination_extra_id=exchange.destination_extra_id,
        refund_address=exchange.refund_address, refund_extra_id=exchange.refund_extra_id,
        deposit_address=exchange.deposit_address if funding else None,
        deposit_extra_id=exchange.deposit_extra_id if funding else None,
        deposit_memo_required=exchange.payin_memo_required,
        deposit_valid_until=exchange.deposit_valid_until.isoformat() if exchange.deposit_valid_until else None,
        status=exchange.status, compliance_required=exchange.status in REVIEW_STATES,
        provider_tracking_url=f"https://changenow.io/exchange/txs/{identifier}"
        if identifier and PROVIDER_ID.fullmatch(identifier) else None,
        flow=exchange.flow, rate_id=exchange.rate_id, payin_hash=exchange.payin_hash,
        payout_hash=exchange.payout_hash, refund_hash=exchange.refund_hash,
        checked_at=exchange.checked_at.isoformat() if exchange.checked_at else None,
        created_at=exchange.created_at.isoformat(), updated_at=exchange.updated_at.isoformat(),
    )


@router.get("/capabilities")
def capabilities(response: Response, current_user: User = Depends(get_current_user)):
    response.headers["Cache-Control"] = "no-store"
    configured = settings.CHANGENOW_BASE_URL.rstrip("/") == "https://api.changenow.io" and bool(settings.CHANGENOW_API_KEY)
    return {"provider_configured": configured,
            "exchange_creation_enabled": configured and settings.CHANGENOW_LIVE_ENABLED}


@router.get("/currencies")
def get_currencies(
    flow: Flow = "standard", q: str = Query("", max_length=100),
    network: AssetCode | None = None, current_user: User = Depends(get_current_user),
):
    term = q.strip().casefold()
    network = code(network) if network is not None else None
    return [asset for asset in ChangeNOWService().get_currencies(flow)
            if (network is None or asset["network"] == network)
            and any(term in asset[key].casefold() for key in ("name", "ticker", "network"))]


@router.get("/networks")
def get_networks(flow: Flow = "standard", current_user: User = Depends(get_current_user)):
    return sorted({asset["network"] for asset in ChangeNOWService().get_currencies(flow)})


@router.get("/market-price")
def get_market_price(
    currency: AssetCode, quote_currency: AssetCode = "usd",
    current_user: User = Depends(get_current_user),
):
    service = ChangeNOWService()
    currency, quote_currency = code(currency), code(quote_currency)
    if currency == quote_currency or not any(item["ticker"] == currency for item in service.get_currencies()):
        raise HTTPException(422, "Select a listed cryptocurrency and a different quote currency.")
    data = service.read("/v2/markets/estimate", {
        "fromCurrency": currency, "toCurrency": quote_currency, "fromAmount": "1", "type": "direct",
    })
    service.match_pair(data, {"fromCurrency": currency, "toCurrency": quote_currency, "type": "direct"})
    price = amount_or_none(data.get("toAmount"))
    if amount_or_none(data.get("fromAmount")) != 1 or not price:
        raise HTTPException(502, "ChangeNOW returned an invalid market price.")
    return {"currency": currency, "quote_currency": quote_currency, "price": str(price),
            "source": "changenow", "informational": True, "retrieved_at": datetime.now(timezone.utc).isoformat()}


def _pair(service, from_currency, to_currency, from_network, to_network, flow):
    return service.pair_params(service.validate_currency_pair(
        from_currency=from_currency, to_currency=to_currency,
        from_network=from_network, to_network=to_network, flow=flow,
    ), flow)


def _pair_response(params):
    return {
        "from_currency": params["fromCurrency"], "to_currency": params["toCurrency"],
        "from_network": params["fromNetwork"], "to_network": params["toNetwork"],
    }


@router.get("/validate", response_model=ChangeNOWPairValidationResponse)
def validate_currency_pair(
    from_currency: AssetCode, to_currency: AssetCode, from_network: AssetCode | None = None,
    to_network: AssetCode | None = None, flow: Flow = "standard", current_user: User = Depends(get_current_user),
):
    service = ChangeNOWService()
    params = _pair(service, from_currency, to_currency, from_network, to_network, flow)
    service.limits(params)
    return {"valid": True, **_pair_response(params)}


@router.get("/limits")
def get_limits(
    from_currency: AssetCode, to_currency: AssetCode, from_network: AssetCode | None = None,
    to_network: AssetCode | None = None, flow: Flow = "standard", current_user: User = Depends(get_current_user),
):
    service = ChangeNOWService()
    params = _pair(service, from_currency, to_currency, from_network, to_network, flow)
    minimum, maximum = service.limits(params)
    return {**_pair_response(params), "flow": flow, "min_amount": str(minimum),
            "max_amount": str(maximum) if maximum is not None else None}


@router.post("/quote")
def create_quote(payload: ChangeNOWQuoteRequest, response: Response,
                 current_user: User = Depends(get_current_user)):
    service = ChangeNOWService()
    params = _pair(service, payload.from_currency, payload.to_currency, payload.from_network,
                   payload.to_network, payload.flow)
    minimum, maximum = service.limits(params)
    enforce_limits(payload.from_amount, minimum, maximum)
    quote = service.quote(params, payload.from_amount)
    quoted_at = datetime.now(timezone.utc)
    token = issue_quote(current_user.id, params, payload.from_amount, quote)
    response.headers["Cache-Control"] = "no-store"
    return {
        **_pair_response(params), "flow": payload.flow, "from_amount": str(payload.from_amount),
        "to_amount": str(quote["to_amount"]), "min_amount": str(minimum),
        "max_amount": str(maximum) if maximum is not None else None,
        "deposit_fee": str(quote["deposit_fee"]) if quote["deposit_fee"] is not None else None,
        "withdrawal_fee": str(quote["withdrawal_fee"]) if quote["withdrawal_fee"] is not None else None,
        "rate_id": quote["rate_id"] if payload.flow == "fixed-rate" else None,
        "valid_until": quote["valid_until"] if payload.flow == "fixed-rate" else quoted_at + timedelta(minutes=5),
        "warning": quote["warning"], "quote_token": token, "quoted_at": quoted_at.isoformat(),
    }


@router.post("/validate-address")
def validate_address(payload: ChangeNOWAddressRequest, response: Response,
                     current_user: User = Depends(require_approved_kyc)):
    service = ChangeNOWService()
    asset = service.asset(service.get_currencies(), payload.currency, payload.network, "buy")
    result = service.validate_address(asset, payload.address, payload.extra_id)
    response.headers["Cache-Control"] = "no-store"
    return {"currency": asset["ticker"], "network": asset["network"], **result}


@router.post("/exchanges", response_model=ChangeNOWExchangeResponse, status_code=201,
             responses={200: {"description": "Idempotent replay"}, 202: {"description": "Pending review"}})
def create_exchange(
    payload: ChangeNOWExchangeCreate, response: Response,
    key: str = Header(alias="Idempotency-Key", min_length=1, max_length=100, pattern=r"^[A-Za-z0-9._:-]+$"),
    current_user: User = Depends(require_approved_kyc), db: Session = Depends(get_db),
):
    exchange, created = persist_exchange(db, current_user, payload, key)
    response.status_code = 202 if not exchange.provider_transaction_id else (201 if created else 200)
    response.headers["Cache-Control"] = "no-store"
    return _exchange_response(exchange, include_deposit_details=has_approved_kyc(db, current_user.id))


@router.get("/exchanges", response_model=list[ChangeNOWExchangeResponse])
def get_exchange_history(
    response: Response, offset: int = Query(0, ge=0), limit: int = Query(50, ge=1, le=100),
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    rows = db.scalars(select(CryptoExchange).where(CryptoExchange.user_id == current_user.id)
                     .order_by(CryptoExchange.created_at.desc(), CryptoExchange.id.desc()).offset(offset).limit(limit))
    response.headers["Cache-Control"] = "no-store"
    return [_exchange_response(row, include_deposit_details=False) for row in rows]


@router.get("/exchanges/{exchange_id}", response_model=ChangeNOWExchangeResponse)
def get_exchange(
    exchange_id: UUID, response: Response,
    current_user: User = Depends(get_current_user), db: Session = Depends(get_db),
):
    exchange = db.scalar(select(CryptoExchange).where(
        CryptoExchange.id == exchange_id, CryptoExchange.user_id == current_user.id,
    ))
    if exchange is None:
        raise HTTPException(404, "Exchange not found.")
    verified = False
    if exchange.provider_transaction_id:
        try:
            exchange, _ = reconcile_exchange(db, exchange.id)
            db.commit()
            verified = True
        except HTTPException:
            db.rollback()
    response.headers["Cache-Control"] = "no-store"
    return _exchange_response(exchange, include_deposit_details=verified and has_approved_kyc(db, current_user.id))


async def callback_hint(
    request: Request,
    timestamp: str | None = Header(default=None, alias="X-Alpa-Timestamp"),
    signature: str | None = Header(default=None, alias="X-Alpa-Signature"),
) -> tuple[dict, str | None]:
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 32768:
            raise HTTPException(413, "ChangeNOW callback is too large.")
    if secret := settings.CHANGENOW_WEBHOOK_SECRET:
        if (
            not timestamp or not re.fullmatch(r"[0-9]{1,12}", timestamp)
            or abs(time.time() - int(timestamp)) > 300
            or not signature or not re.fullmatch(r"[a-f0-9]{64}", signature)
        ):
            raise HTTPException(401, "Invalid callback relay signature.")
        wanted = hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()
        if not hmac.compare_digest(wanted, signature):
            raise HTTPException(401, "Invalid callback relay signature.")
    elif not settings.CHANGENOW_WEBHOOK_ALLOW_UNSIGNED:
        raise HTTPException(401, "ChangeNOW callbacks are disabled.")
    try:
        payload = json.loads(body)
        if isinstance(payload, dict):
            return payload, hashlib.sha256(body).hexdigest() if secret else None
    except (ValueError, RecursionError):
        pass
    raise HTTPException(400, "Invalid ChangeNOW callback.")


@router.post("/webhook")
def changenow_webhook(
    hint: tuple[dict, str | None] = Depends(callback_hint), db: Session = Depends(get_db),
):
    payload, digest = hint
    provider_id = first_value(payload, "id", "transactionId", "transaction_id")
    if not isinstance(provider_id, str) or not PROVIDER_ID.fullmatch(provider_id):
        raise HTTPException(400, "Invalid ChangeNOW transaction ID.")
    row = db.scalar(select(CryptoExchange).where(
        CryptoExchange.provider == "changenow", CryptoExchange.provider_transaction_id == provider_id,
    ).with_for_update())
    if row is None or (digest is not None and row.callback_digest == digest):
        return {"success": True, "processed": False}
    row.callback_digest = digest
    row.reconcile_requested_at = datetime.now(timezone.utc)
    exchange_id = row.id
    db.commit()
    exchange, changed = reconcile_exchange(db, exchange_id)
    result = {"success": True, "processed": True, "status_changed": changed, "status": exchange.status}
    db.commit()
    return result
