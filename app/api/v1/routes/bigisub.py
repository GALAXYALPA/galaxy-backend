import httpx
from datetime import datetime, timezone
from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select
from sqlalchemy.orm import Session
from pydantic import BaseModel, Field

from app.auth.admin import get_current_admin
from app.auth.dependencies import get_current_user
from app.api.v1.routes.pricing import PriceTerms
from app.api.v1.routes.pricing import _naira_kobo
from app.models.bigisub_catalogue import BigisubCatalogueProduct
from app.bigisub.service import BigisubService
from app.database.database import get_db
from app.models.product_price import ProductPriceVersion
from app.core.config import settings
from app.bigisub.purchases import PurchaseProvider, purchase_provider


router = APIRouter(
    prefix="/bigisub",
    tags=["Bigisub"],
)


def get_bigisub_service() -> BigisubService:
    return BigisubService()


# ============================================================
# REQUEST MODELS
# ============================================================

class AirtimePurchaseRequest(BaseModel):
    network: int
    phone_number: str = Field(..., min_length=5)
    amount: str
    airtime_type: str = "vtu"
    pin: str = Field(..., min_length=4, max_length=4)


class ElectricityPurchaseRequest(BaseModel):
    disco: str = Field(..., min_length=2, max_length=50)
    meter_number: str = Field(..., min_length=5, max_length=50)
    meter_type: str = Field(
        ...,
        pattern="^(prepaid|postpaid)$",
    )
    amount: str = Field(..., min_length=1)


@router.get("/wallet/balance")
def get_wallet_balance(
    admin=Depends(get_current_admin),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_wallet_balance()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        ) from exc


# ============================================================
# AIRTIME
# ============================================================

@router.post("/airtime/purchase")
def purchase_airtime(
    payload: AirtimePurchaseRequest,
    current_user=Depends(get_current_user),
):
    raise HTTPException(409, "Direct airtime purchases are not accepted. Use the approved product quote and confirmation workflow at /api/v1/utilities.")



# ============================================================
# DATA
# ============================================================

@router.get("/data/plans")
def get_data_plans(
    response: Response,
    current_user=Depends(get_current_user),
    service: BigisubService = Depends(get_bigisub_service),
    db: Session = Depends(get_db),
    provider: PurchaseProvider | None = Depends(purchase_provider),
):
    response.headers["Cache-Control"] = "no-store"
    try:
        catalog = service.get_data_plans()
    except (RuntimeError, httpx.HTTPError, ValueError) as exc:
        raise HTTPException(502, "Data plans are currently unavailable.") from exc
    if not isinstance(catalog, dict) or catalog.get("success") is not True:
        raise HTTPException(502, "Data plans are currently unavailable.")
    plans = catalog.get("data")
    if not isinstance(plans, list):
        raise HTTPException(502, "Invalid data catalogue.")

    provider_rows = [
        plan for plan in plans
        if isinstance(plan, dict) and type(plan.get("id")) is int
    ]
    products = {
        f"bigisub.data.{plan['id']}": plan
        for plan in provider_rows
        if plan.get("plan_disabled") is False
    }
    if not products:
        return {"success": True, "data": [], "catalogue_status": {
            "status": "empty" if not provider_rows else "unavailable",
            "supplier_products": len(provider_rows), "provider_available_products": 0,
            "priced_products": 0, "eligible_products": 0, "featured_products": 0,
            "awaiting_pricing_products": 0, "unavailable_products": len(provider_rows),
        }}

    current_prices = db.scalars(
        select(ProductPriceVersion)
        .where(ProductPriceVersion.product.in_(products))
        .distinct(ProductPriceVersion.product)
        .order_by(ProductPriceVersion.product, ProductPriceVersion.version.desc())
    )
    data = []
    priced_products: set[str] = set()
    unavailable_products = sum(1 for plan in provider_rows if plan.get("plan_disabled") is True)
    for row in current_prices:
        terms = PriceTerms.model_validate(row.terms)
        plan = products[row.product]
        if terms.active:
            priced_products.add(row.product)
        supplier = db.get(BigisubCatalogueProduct, row.product)
        actual_cost = _naira_kobo(plan.get("amount"))
        cost = terms.provider_cost_kobo
        if (supplier is None or not supplier.provider_available or supplier.provider_disabled
                or supplier.provider_product_id != str(plan["id"])
                or supplier.provider_cost_kobo is None or actual_cost != supplier.provider_cost_kobo
                or not terms.active or cost is None or cost != supplier.provider_cost_kobo
                or not terms.minimum_kobo <= cost <= terms.maximum_kobo):
            unavailable_products += 1
            continue
        _, total = terms.calculate(cost)
        if total < actual_cost + terms.minimum_profit_kobo:
            continue
        promotion_live = bool(
            terms.promotion_active and terms.promotion_starts_at and terms.promotion_expires_at
            and terms.promotion_starts_at <= datetime.now(timezone.utc)
            < terms.promotion_expires_at
        )
        provider_service_ready = bool(provider and getattr(provider, "product_available", lambda _: False)("data"))
        purchase_available = bool(settings.BIGISUB_PURCHASES_ENABLED and provider_service_ready
                                  and settings.BIGISUB_LIVE_DISPATCH_ENABLED)
        unavailable_reason = None if purchase_available else (
            "provider_purchases_disabled" if not settings.BIGISUB_PURCHASES_ENABLED else
            "service_not_verified_or_provider_configuration_unavailable" if not provider_service_ready else
            "live_dispatch_paused"
        )
        data.append({
            **{key: plan[key] for key in (
                "id", "network", "network_name", "plantype", "size", "plan_volume", "validity",
            ) if key in plan},
            "product": row.product,
            "price_version": row.version,
            "face_value_kobo": terms.minimum_kobo,
            "currency": "NGN",
            "total_kobo": total,
            "amount": f"{total // 100}.{total % 100:02d}",
            "plan_disabled": False,
            "purchase_available": purchase_available,
            "purchase_unavailable_reason": unavailable_reason,
            "featured": terms.featured and promotion_live,
            "promotion_active": promotion_live,
            "promotion_price_kobo": terms.promotion_price_kobo if promotion_live else None,
            "promotion_starts_at": terms.promotion_starts_at,
            "promotion_expires_at": terms.promotion_expires_at,
        })
    awaiting_pricing = len(set(products) - priced_products)
    status = "available" if data else "awaiting_pricing" if awaiting_pricing else "unavailable"
    return {"success": True, "data": data, "catalogue_status": {
        "status": status,
        "supplier_products": len(provider_rows),
        "provider_available_products": len(products),
        "priced_products": len(priced_products),
        "eligible_products": len(data),
        "featured_products": sum(1 for plan in data if plan["featured"]),
        "awaiting_pricing_products": awaiting_pricing,
        "unavailable_products": unavailable_products,
    }}


# ============================================================
# CABLE TV
# ============================================================

@router.get("/cable/plans")
def get_cable_plans(
    current_user=Depends(get_current_user),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_cable_plans()
    except (RuntimeError, httpx.HTTPError, ValueError) as exc:
        raise HTTPException(
            status_code=502,
            detail="Cable plans are currently unavailable.",
        ) from exc


# ============================================================
# RECHARGE PIN
# ============================================================

@router.get("/recharge-pin/plans")
def get_recharge_pin_plans(
    current_user=Depends(get_current_user),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_recharge_pin_plans()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        ) from exc


# ============================================================
# RESULT CHECKER
# ============================================================

@router.get("/result-checker/prices")
def get_result_checker_prices(
    current_user=Depends(get_current_user),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_result_checker_prices()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        ) from exc


# ============================================================
# INTERNET / SMILE
# ============================================================

@router.get("/smile/plans")
def get_smile_plans(
    current_user=Depends(get_current_user),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_smile_plans()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        ) from exc


# ============================================================
# BETTING
# ============================================================

@router.get("/betting/billers")
def get_betting_billers(
    current_user=Depends(get_current_user),
    service: BigisubService = Depends(get_bigisub_service),
):
    try:
        return service.get_betting_billers()
    except RuntimeError as exc:
        raise HTTPException(
            status_code=502,
            detail=str(exc),
        ) from exc


# ============================================================
# ELECTRICITY
# ============================================================

@router.post("/electricity/purchase")
def purchase_electricity(
    payload: ElectricityPurchaseRequest,
    current_user=Depends(get_current_user),
):
    raise HTTPException(409, "Direct electricity purchases are not accepted. Use the approved product quote and confirmation workflow at /api/v1/utilities.")
