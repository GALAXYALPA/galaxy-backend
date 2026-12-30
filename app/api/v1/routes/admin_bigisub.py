from datetime import datetime, timezone
from decimal import Decimal
import json

from fastapi import APIRouter, Depends, HTTPException, status

from app.auth.admin import get_current_admin
from app.bigisub.service import BigisubService
from app.core.config import settings
from app.models.admin import Admin
from app.schemas.admin_bigisub import (
    AdminBigisubStatusResponse,
    AdminBigisubWalletResponse,
)


router = APIRouter(
    prefix="/admin/bigisub",
    tags=["Admin Bigisub"],
)


def get_bigisub_service() -> BigisubService:
    return BigisubService()


def _build_wallet_response(data: dict) -> AdminBigisubWalletResponse:
    if not isinstance(data, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Bigisub wallet response does not contain valid data",
        )

    try:
        balance = Decimal(str(data["balance"]))
        pending = Decimal(str(data["pending_amount"]))
        if (not balance.is_finite() or not pending.is_finite() or balance < 0
                or pending < 0 or pending > balance):
            raise ValueError
    except (KeyError, TypeError, ValueError, ArithmeticError) as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Bigisub wallet response has invalid balance information",
        ) from exc

    return AdminBigisubWalletResponse(
        id=data.get("id"),
        username=data.get("username"),
        email=data.get("email"),
        full_name=data.get("full_name"),
        balance=balance,
        pending_amount=pending,
        available_balance=balance - pending,
        referal_balance=Decimal(
            str(data.get("referal_balance", "0"))
        ),
        user_type=data.get("user_type"),
        reserved_account_number=data.get(
            "reserved_account_number"
        ),
        bank_name=data.get("bank_name"),
        account_name=data.get("account_name"),
    )


def _provider_data_response(
    response: dict,
    default_message: str,
) -> dict:
    if not isinstance(response, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Invalid response received from Bigisub",
        )

    if response.get("success") is False:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=response.get(
                "message",
                default_message,
            ),
        )

    return response


@router.get(
    "/wallet",
    response_model=AdminBigisubWalletResponse,
)
def admin_get_bigisub_wallet(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        response = service.get_wallet_balance()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc

    response = _provider_data_response(
        response,
        "Bigisub wallet request failed",
    )

    return _build_wallet_response(response.get("data"))


@router.get(
    "/status",
    response_model=AdminBigisubStatusResponse,
)
def admin_get_bigisub_status(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        response = service.get_wallet_balance()
    except RuntimeError as exc:
        return AdminBigisubStatusResponse(
            provider="bigisub",
            status="unavailable",
            message=str(exc),
            wallet=AdminBigisubWalletResponse(
                id=0,
                username="",
                email="",
                full_name="",
                balance=Decimal("0"),
                pending_amount=Decimal("0"),
                available_balance=Decimal("0"),
                referal_balance=Decimal("0"),
                user_type="",
            ),
            purchases_enabled=settings.BIGISUB_PURCHASES_ENABLED,
            live_dispatch_enabled=settings.BIGISUB_LIVE_DISPATCH_ENABLED,
            verified_services=[item.strip() for item in settings.BIGISUB_VERIFIED_SERVICES.split(",") if item.strip()],
            low_balance_threshold_kobo=settings.BIGISUB_LOW_BALANCE_THRESHOLD_KOBO,
        )

    if not isinstance(response, dict):
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Invalid response received from Bigisub",
        )

    if response.get("success") is False:
        return AdminBigisubStatusResponse(
            provider="bigisub",
            status="unavailable",
            message=response.get(
                "message",
                "Bigisub provider request failed",
            ),
            wallet=AdminBigisubWalletResponse(
                id=0,
                username="",
                email="",
                full_name="",
                balance=Decimal("0"),
                pending_amount=Decimal("0"),
                referal_balance=Decimal("0"),
                user_type="",
            ),
            purchases_enabled=settings.BIGISUB_PURCHASES_ENABLED,
            live_dispatch_enabled=settings.BIGISUB_LIVE_DISPATCH_ENABLED,
            verified_services=[item.strip() for item in settings.BIGISUB_VERIFIED_SERVICES.split(",") if item.strip()],
            low_balance_threshold_kobo=settings.BIGISUB_LOW_BALANCE_THRESHOLD_KOBO,
        )

    wallet = _build_wallet_response(response.get("data"))

    return AdminBigisubStatusResponse(
        provider="bigisub",
        status="connected",
        message=response.get(
            "message",
            "Bigisub provider is connected",
        ),
        wallet=wallet,
        purchases_enabled=settings.BIGISUB_PURCHASES_ENABLED,
        live_dispatch_enabled=settings.BIGISUB_LIVE_DISPATCH_ENABLED,
        verified_services=[item.strip() for item in settings.BIGISUB_VERIFIED_SERVICES.split(",") if item.strip()],
        low_balance_threshold_kobo=settings.BIGISUB_LOW_BALANCE_THRESHOLD_KOBO,
    )


@router.get("/reconciliation/worker")
def admin_get_bigisub_reconciliation_worker(
    admin: Admin = Depends(get_current_admin),
):
    """Return the sanitized, expiring heartbeat from the utility-only worker."""
    from redis import Redis
    from redis.exceptions import RedisError

    key = "alpa:worker:bigisub-utility-reconciliation:heartbeat:v1"
    client = Redis.from_url(
        settings.REDIS_URL,
        decode_responses=True,
        socket_connect_timeout=1,
        socket_timeout=1,
    )
    try:
        raw = client.get(key)
    except RedisError:
        return {
            "enabled": settings.BIGISUB_RECONCILIATION_WORKER_ENABLED,
            "status": "monitoring_unavailable",
            "heartbeat": None,
        }
    finally:
        client.close()

    if raw is None:
        return {
            "enabled": settings.BIGISUB_RECONCILIATION_WORKER_ENABLED,
            "status": "not_running" if settings.BIGISUB_RECONCILIATION_WORKER_ENABLED else "disabled",
            "heartbeat": None,
        }
    try:
        heartbeat = json.loads(raw)
        checked_at = datetime.fromisoformat(heartbeat["checked_at"])
        if checked_at.tzinfo is None:
            raise ValueError
        age_seconds = max(0, int((datetime.now(timezone.utc) - checked_at).total_seconds()))
        if age_seconds > settings.BIGISUB_RECONCILIATION_INTERVAL_SECONDS * 3:
            raise ValueError
        safe = {
            "checked_at": checked_at.isoformat(),
            "cycle_status": heartbeat.get("cycle_status"),
            "checked": heartbeat.get("checked", 0),
            "fulfilled": heartbeat.get("fulfilled", 0),
            "refunded": heartbeat.get("refunded", 0),
            "pending": heartbeat.get("pending", 0),
            "age_seconds": age_seconds,
        }
        if type(safe["checked"]) is not int or type(safe["fulfilled"]) is not int \
                or type(safe["refunded"]) is not int or type(safe["pending"]) is not int:
            raise ValueError
    except (KeyError, TypeError, ValueError, json.JSONDecodeError):
        return {
            "enabled": settings.BIGISUB_RECONCILIATION_WORKER_ENABLED,
            "status": "stale_or_invalid_heartbeat",
            "heartbeat": None,
        }
    return {
        "enabled": settings.BIGISUB_RECONCILIATION_WORKER_ENABLED,
        "status": (
            "disabled" if not settings.BIGISUB_RECONCILIATION_WORKER_ENABLED else
            "healthy" if safe["cycle_status"] in ("ok", "disabled") else "degraded"
        ),
        "heartbeat": safe,
    }


@router.get("/data/plans")
def admin_get_data_plans(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_data_plans()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc


@router.get("/cable/plans")
def admin_get_cable_plans(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_cable_plans()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc


@router.get("/recharge-pin/plans")
def admin_get_recharge_pin_plans(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_recharge_pin_plans()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc


@router.get("/result-checker/prices")
def admin_get_result_checker_prices(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_result_checker_prices()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc


@router.get("/smile/plans")
def admin_get_smile_plans(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_smile_plans()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc


@router.get("/betting/billers")
def admin_get_betting_billers(
    admin: Admin = Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_betting_billers()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=str(exc),
        ) from exc
