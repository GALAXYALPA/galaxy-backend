from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
import re
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.admin import require_super_admin
from app.auth.dependencies import get_current_user
from app.core.config import settings
from app.database.database import get_db
from app.bigisub.catalogue import AMOUNT_SERVICES, UtilityProduct
from app.bigisub.service import BigisubService
from app.models.admin import Admin
from app.models.product_price import ProductPriceVersion
from app.services.admin_audit import create_admin_audit_log


router = APIRouter(tags=["Pricing"])
Product = Annotated[str, Path(pattern=r"^[a-z0-9][a-z0-9._-]{0,99}$")]
Money = Annotated[int, Field(ge=0, le=10**15)]


class PriceTerms(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    active: bool
    provider_cost_kobo: Money | None = None
    selling_price_kobo: Money | None = None
    fixed_markup_kobo: Money = 0
    markup_bps: int = Field(default=0, ge=0, le=100_000)
    fee_kobo: Money = 0
    minimum_profit_kobo: Money = 0
    minimum_kobo: Money
    maximum_kobo: Money
    utility: UtilityProduct | None = None
    featured: bool = False
    promotion_active: bool = False
    promotion_price_kobo: Money | None = None
    promotion_starts_at: datetime | None = None
    promotion_expires_at: datetime | None = None

    @model_validator(mode="after")
    def validate_terms(self):
        if not 0 < self.minimum_kobo <= self.maximum_kobo:
            raise ValueError("Set positive and ordered transaction limits.")
        if self.provider_cost_kobo == 0 or self.selling_price_kobo == 0:
            raise ValueError("Fixed costs and prices must be positive.")
        if self.minimum_kobo != self.maximum_kobo and self.selling_price_kobo is not None:
            raise ValueError("Variable-amount services must use a fixed or percentage markup, not a fixed selling price.")
        if self.selling_price_kobo is not None and (self.fixed_markup_kobo or self.markup_bps):
            raise ValueError("Set either an explicit selling price or a markup.")
        cost = self.provider_cost_kobo if self.provider_cost_kobo is not None else (
            self.minimum_kobo + (self.utility.provider_fee_kobo if self.utility else 0)
        )
        regular = self.selling_price_kobo
        if regular is None:
            regular = cost + self.fixed_markup_kobo + (cost * self.markup_bps + 5_000) // 10_000
        if regular + self.fee_kobo < cost + self.minimum_profit_kobo:
            raise ValueError("The configured price is below the minimum permitted gross profit.")
        if self.promotion_active:
            if (self.promotion_price_kobo is None or self.promotion_starts_at is None
                    or self.promotion_expires_at is None):
                raise ValueError("An active promotion needs price, start, and expiry values.")
            start = self.promotion_starts_at
            expiry = self.promotion_expires_at
            if start.tzinfo is None or expiry.tzinfo is None or start >= expiry:
                raise ValueError("Promotion dates must include a timezone and start before expiry.")
            normal = regular
            if self.promotion_price_kobo < cost or self.promotion_price_kobo > normal:
                raise ValueError("Promotional price must remain between provider cost and regular selling price.")
            if self.promotion_price_kobo + self.fee_kobo < cost + self.minimum_profit_kobo:
                raise ValueError("Promotional price is below the minimum permitted gross profit.")
        if self.utility is not None:
            if self.utility.service == "cable" and self.minimum_kobo != self.maximum_kobo:
                raise ValueError("Configure each cable plan with its fixed provider package amount.")
            if self.utility.service not in AMOUNT_SERVICES and (
                self.provider_cost_kobo is None or self.minimum_kobo != self.maximum_kobo
            ):
                raise ValueError("A package requires fixed face value and provider cost.")
            if self.utility.service in AMOUNT_SERVICES and self.minimum_kobo != self.maximum_kobo and self.provider_cost_kobo is not None:
                raise ValueError("Variable amounts must use face value plus the configured provider fee.")
            if self.provider_cost_kobo is not None and self.utility.provider_fee_kobo:
                raise ValueError("An explicit provider cost already includes provider fees.")
        return self

    def cost(self, face_value_kobo: int) -> int:
        if self.provider_cost_kobo is not None:
            return self.provider_cost_kobo
        return face_value_kobo + (self.utility.provider_fee_kobo if self.utility else 0)

    def calculate(self, face_value_kobo: int) -> tuple[int, int]:
        cost = self.cost(face_value_kobo)
        selling = self.selling_price_kobo
        if selling is None:
            markup = (cost * self.markup_bps + 5_000) // 10_000
            selling = cost + self.fixed_markup_kobo + markup
        if (self.promotion_active and self.promotion_price_kobo is not None
                and self.promotion_starts_at is not None and self.promotion_expires_at is not None
                and self.promotion_starts_at <= datetime.now(timezone.utc) < self.promotion_expires_at):
            selling = self.promotion_price_kobo
        return selling, selling + self.fee_kobo


class PublishPrice(PriceTerms):
    previous_version: int = Field(ge=0, lt=2**31 - 1)
    change_reason: str = Field(default="Administrator price update", min_length=5, max_length=300)


class BulkPriceEntry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    product: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,99}$")
    previous_version: int = Field(ge=0, lt=2**31 - 1)
    terms: PriceTerms


class BulkPublish(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    items: list[BulkPriceEntry] = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=5, max_length=300)

    @model_validator(mode="after")
    def unique_products(self):
        products = [item.product for item in self.items]
        if len(products) != len(set(products)):
            raise ValueError("A product may appear only once in a bulk pricing update.")
        for item in self.items:
            if item.terms.utility is not None and not item.product.startswith(f"bigisub.{item.terms.utility.service}."):
                raise ValueError("Product key must match its utility service.")
        return self


class BulkDeactivateItem(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    product: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,99}$")
    previous_version: int = Field(ge=1, lt=2**31 - 1)


class BulkDeactivate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    items: list[BulkDeactivateItem] = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=5, max_length=300)


def versions(product: str):
    return (
        select(ProductPriceVersion)
        .where(ProductPriceVersion.product == product)
        .order_by(ProductPriceVersion.version.desc())
    )


def details(row: ProductPriceVersion) -> dict:
    return {
        "product": row.product, "version": row.version, "created_at": row.created_at,
        **row.terms,
    }


def _naira_kobo(value) -> int | None:
    if type(value) not in (int, float, str, Decimal):
        return None
    try:
        amount = Decimal(str(value)) * 100
    except (InvalidOperation, ValueError):
        return None
    if not amount.is_finite() or amount != amount.to_integral_value() or amount < 0 or amount > 10**15:
        return None
    return int(amount)


def _provider_items(service: str, response: dict) -> list[dict]:
    if not isinstance(response, dict) or response.get("success") is not True:
        raise ValueError("Provider catalogue response is invalid.")
    data = response.get("data")
    if service in {"electricity", "exam"} and isinstance(data, dict):
        data = data.get("providers" if service == "electricity" else "prices")
    if not isinstance(data, list):
        raise ValueError("Provider catalogue rows are unavailable.")
    return [item for item in data if isinstance(item, dict)]


def _discovered_products(service: str, item: dict) -> list[dict]:
    """Build admin product rows only from identifiers returned by BigiSub."""
    from app.bigisub.catalogue import NETWORKS

    row = None
    provider_minimum = provider_maximum = None
    unavailable_reason = None
    if service == "airtime":
        network = item.get("network")
        if type(network) is int and network in NETWORKS:
            label = f"{NETWORKS[network]} Airtime"
            row = (f"bigisub.airtime.{NETWORKS[network].lower()}",
                   {"service": "airtime", "network": network, "label": label}, None, None)
    elif service == "data":
        identifier, network = item.get("id"), item.get("network")
        cost = _naira_kobo(item.get("amount"))
        if type(identifier) is int and type(network) is int and network in NETWORKS:
            network_name = item.get("network_name")
            network_matches = isinstance(network_name, str) and network_name.casefold() == NETWORKS[network].casefold()
            raw_size = item.get("size")
            size_unit = item.get("plan_volume")
            size = None
            if isinstance(raw_size, str) and raw_size.strip():
                size = raw_size.strip()
            elif type(raw_size) in (int, float, Decimal) and not isinstance(raw_size, bool):
                try:
                    numeric_size = Decimal(str(raw_size))
                    if numeric_size.is_finite() and numeric_size > 0:
                        size_text = format(numeric_size.normalize(), "f")
                        unit = str(size_unit).strip() if isinstance(size_unit, str) else ""
                        size = f"{size_text} {unit}".strip()
                except InvalidOperation:
                    size = None
            if size is None and isinstance(size_unit, str) and re.search(r"\d", size_unit):
                size = size_unit.strip()
            plan_type = item.get("plantype")
            validity = item.get("validity")
            missing = []
            if size is None:
                missing.append("data size")
            if not isinstance(plan_type, str) or not plan_type.strip():
                missing.append("plan type")
            if not isinstance(validity, str) or not validity.strip():
                missing.append("validity")
            if cost is None or cost <= 0:
                missing.append("supplier amount")
            if not network_matches:
                missing.append("network_name matching network ID")
            label = " · ".join((
                network_name if network_matches else "Provider network unavailable",
                size or "Provider data size unavailable",
                plan_type.strip() if isinstance(plan_type, str) and plan_type.strip() else "Provider plan category unavailable",
                validity.strip() if isinstance(validity, str) and validity.strip() else "Provider validity unavailable",
            ))
            unavailable_reason = "Provider fields incomplete: " + ", ".join(missing) if missing else None
            row = (f"bigisub.data.{identifier}", {"service": "data", "network": network,
                   "plan": identifier, "label": label}, cost if cost and cost > 0 else None,
                   bool(item.get("plan_disabled")))
    elif service == "cable":
        provider, variation, cost = item.get("cable_name"), item.get("variation_code"), _naira_kobo(item.get("amount"))
        if isinstance(provider, str) and isinstance(variation, str) and cost and cost > 0:
            code = variation.lower()
            if re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,99}", code) and provider.lower() in {"dstv", "gotv", "startimes", "showmax"}:
                package_name = item.get("product_name")
                if not isinstance(package_name, str) or not package_name.strip():
                    package_name = "Provider package name unavailable"
                    unavailable_reason = "Provider package name is missing."
                row = (f"bigisub.cable.{provider.lower()}.{code}", {"service": "cable", "code": provider.lower(),
                       "variation_code": variation, "label": package_name}, cost, False)
    elif service == "electricity":
        provider = item.get("code")
        if isinstance(provider, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", provider):
            charge_type = item.get("service_charge_type", "fixed")
            if charge_type not in {"fixed", None, ""}:
                return []
            fee = _naira_kobo(item.get("service_charge", 0))
            result = []
            for meter in ("prepaid", "postpaid"):
                label = f"{item.get('name', provider)} · {meter.title()}"
                minimum = _naira_kobo(item.get(f"min_{meter}_amount", item.get("min_amount")))
                result.append({"product": f"bigisub.electricity.{provider.lower()}.{meter}",
                               "utility": {"service": "electricity", "code": provider,
                                           "meter_type": meter, "label": label,
                                           "provider_fee_kobo": fee or 0},
                               "provider_product_id": provider,
                               "provider_metadata": {key: item[key] for key in (
                                   "code", "name", "description", "service_charge", "service_charge_type",
                                   f"min_{meter}_amount", "min_amount") if key in item},
                               "provider_cost_kobo": None, "face_value_kobo": None,
                               "minimum_kobo": minimum, "maximum_kobo": None,
                               "provider_available": True, "provider_disabled": False})
            return result
    elif service == "exam":
        code, cost = item.get("code"), _naira_kobo(item.get("amount"))
        if not code:
            code = item.get("exam_type")
        if isinstance(code, str) and code.upper() in {"WAEC", "NECO", "NABTEB"} and cost and cost > 0:
            normalized = code.upper()
            row = (f"bigisub.exam.{normalized.lower()}", {"service": "exam", "code": normalized,
                   "label": str(item.get("name") or f"{normalized} PIN")}, cost, False)
    elif service == "recharge":
        identifier, cost = item.get("id"), _naira_kobo(item.get("regular_price"))
        size = str(item.get("size", ""))
        face = _naira_kobo(size.upper().replace("N", "").replace(",", "").strip())
        network = item.get("network")
        if type(identifier) is int and network in NETWORKS and cost and cost > 0 and face and face > 0:
            label = str(item.get("info") or f"{NETWORKS[network]} {size} Recharge PIN")
            row = (f"bigisub.recharge.{identifier}", {"service": "recharge", "plan": identifier, "label": label}, cost, False)
            row = (*row[:3], {"face_value_kobo": face})
            provider_minimum = provider_maximum = face
    elif service == "smile":
        identifier, cost = item.get("id"), _naira_kobo(item.get("plan_price"))
        if type(identifier) is int and cost and cost > 0:
            label = str(item.get("name") or item.get("variation_code") or f"Smile plan {identifier}")
            row = (f"bigisub.smile.{identifier}", {"service": "smile", "plan": identifier, "label": label}, cost, False)
    elif service == "betting":
        code = item.get("code") or item.get("biller_code")
        minimum, maximum = _naira_kobo(item.get("min_amount")), _naira_kobo(item.get("max_amount"))
        if isinstance(code, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,80}", code) and minimum and maximum and minimum <= maximum:
            label = str(item.get("name") or code)
            row = (f"bigisub.betting.{code.lower()}", {"service": "betting", "code": code, "label": label}, None, False)
            provider_minimum, provider_maximum = minimum, maximum
    if row is None:
        return []
    product, utility, cost, disabled = row
    face_override = disabled if isinstance(disabled, dict) else None
    provider_disabled = disabled is True
    face = face_override.get("face_value_kobo") if face_override else cost
    if provider_minimum is None and cost is not None:
        provider_minimum = provider_maximum = face or cost
    provider_id_value = utility.get("variation_code", utility.get("code", utility.get("plan", utility.get("network", product.rsplit(".", 1)[-1]))))
    metadata = {}
    if service == "data":
        metadata = {key: item[key] for key in ("network_name", "plantype", "size", "plan_volume", "validity") if key in item}
    elif service == "cable":
        metadata = {key: item[key] for key in ("cable_name", "product_name", "variation_code", "amount") if key in item}
    return [{"product": product, "utility": utility, "provider_metadata": metadata,
             "provider_cost_kobo": cost,
             "provider_product_id": provider_id_value,
             "face_value_kobo": face, "provider_available": not provider_disabled and unavailable_reason is None,
             "provider_disabled": provider_disabled, "provider_unavailable_reason": unavailable_reason,
             "minimum_kobo": provider_minimum,
             "maximum_kobo": provider_maximum}]


def _stored_pricing(row: ProductPriceVersion) -> dict:
    terms = PriceTerms.model_validate(row.terms)
    face = terms.minimum_kobo
    cost = terms.cost(face)
    selling, total = terms.calculate(face)
    profit = total - cost
    return {
        "product": row.product, "version": row.version, "created_at": row.created_at,
        "active": terms.active, "utility": row.terms.get("utility"),
        "provider_cost_kobo": cost, "selling_price_kobo": selling,
        "fee_kobo": terms.fee_kobo, "total_kobo": total,
        "minimum_profit_kobo": terms.minimum_profit_kobo,
        "gross_profit_kobo": profit,
        "margin_bps": (profit * 10_000 // selling) if selling > 0 else 0,
        "minimum_kobo": terms.minimum_kobo, "maximum_kobo": terms.maximum_kobo,
        "featured": terms.featured, "promotion_active": terms.promotion_active,
        "promotion_price_kobo": terms.promotion_price_kobo,
        "promotion_starts_at": terms.promotion_starts_at,
        "promotion_expires_at": terms.promotion_expires_at,
        # An explicitly active version may intentionally sell at provider cost.
        # Zero markup is a valid administrator-approved price when the profit
        # floor is zero, rather than an unpriced product.
        "priced": terms.active or terms.selling_price_kobo is not None or bool(terms.fixed_markup_kobo or terms.markup_bps),
        "purchase_available": False,
    }


@router.get("/admin/pricing/catalogue")
def pricing_catalogue(
    response: Response,
    refresh: bool = Query(False),
    search: str | None = Query(None, max_length=120),
    category: str | None = Query(None, max_length=40),
    offset: int = Query(0, ge=0),
    limit: int = Query(100, ge=1, le=500),
    admin: Admin = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    """Browse saved price versions and optionally refresh documented BigiSub catalogues.

    Refresh performs catalogue GETs only. It does not publish prices, alter product
    availability, create purchases, reserve wallets, or persist provider values.
    Existing versioned prices remain visible if a provider cannot be reached.
    """
    response.headers["Cache-Control"] = "no-store"
    latest_rows = list(db.scalars(
        select(ProductPriceVersion)
        .where(ProductPriceVersion.product.like("bigisub.%"))
        .distinct(ProductPriceVersion.product)
        .order_by(ProductPriceVersion.product, ProductPriceVersion.version.desc())
    ))
    saved = {row.product: _stored_pricing(row) for row in latest_rows}
    discovered: dict[str, dict] = {}
    services = ("data", "cable", "electricity", "exam", "recharge", "smile", "betting")
    provider_status = {service: {"status": "not_refreshed", "error": None} for service in (*services, "airtime")}
    synced_at = datetime.now(timezone.utc) if refresh else None

    if refresh:
        provider_status["airtime"] = {
            "status": "catalogue_not_documented",
            "error": "BigiSub documents amount-based airtime purchase, but no read-only airtime pricing catalogue endpoint was verified.",
        }
        service = BigisubService()
        calls = {
            "data": service.get_data_plans,
            "cable": service.get_cable_plans,
            "electricity": service.get_electricity_providers,
            "exam": service.get_result_checker_prices,
            "recharge": service.get_recharge_pin_plans,
            "smile": service.get_smile_plans,
            "betting": service.get_betting_billers,
        }
        selected_calls = calls.items() if not category or category == "all" else (
            ((category, calls[category]),) if category in calls else ()
        )
        for name, discover in selected_calls:
            try:
                items = _provider_items(name, discover())
                provider_status[name] = {"status": "available", "error": None}
                for item in items:
                    for product in _discovered_products(name, item):
                        discovered[product["product"]] = product
            except (RuntimeError, ValueError, TypeError):
                # Provider response details and credentials are never reflected in this API.
                provider_status[name] = {"status": "unavailable", "error": "Catalogue refresh failed."}

    rows = []
    for product, price in saved.items():
        current = discovered.get(product)
        service = product.split(".")[1] if len(product.split(".")) > 1 else "unknown"
        if current is not None:
            approved_cost = price["provider_cost_kobo"]
            rows.append({**price, **current,
                         "approved_provider_cost_kobo": approved_cost,
                         "supplier_cost_changed": (current["provider_cost_kobo"] is not None
                                                   and approved_cost is not None
                                                   and current["provider_cost_kobo"] != approved_cost),
                         "active": price["active"], "version": price["version"],
                         "selling_price_kobo": price["selling_price_kobo"],
                         "total_kobo": price["total_kobo"], "gross_profit_kobo": price["gross_profit_kobo"],
                         "margin_bps": price["margin_bps"], "priced": price["priced"],
                         "provider_available": current["provider_available"], "stale": False,
                         "last_sync_at": synced_at})
        else:
            refresh_ok = bool(refresh and provider_status.get(service, {}).get("status") == "available")
            rows.append({**price, "provider_available": False if refresh_ok else None,
                         "stale": not refresh_ok, "last_sync_at": synced_at if refresh_ok else None})
    for product, current in discovered.items():
        if product not in saved:
            rows.append({**current, "version": 0, "active": False, "selling_price_kobo": None,
                         "total_kobo": None, "gross_profit_kobo": None, "margin_bps": None,
                         "fee_kobo": 0, "featured": False, "promotion_active": False,
                         "promotion_price_kobo": None, "promotion_starts_at": None,
                         "promotion_expires_at": None, "priced": False,
                         "purchase_available": False, "stale": False, "last_sync_at": synced_at})

    if category:
        rows = [row for row in rows if row["product"].split(".")[1] == category]
    if search:
        needle = search.casefold().strip()
        rows = [row for row in rows if needle in row["product"].casefold()
                or needle in str((row.get("utility") or {}).get("label", "")).casefold()
                or needle in str(row.get("provider_product_id", "")).casefold()]
    rows.sort(key=lambda row: (str((row.get("utility") or {}).get("label", row["product"])).casefold(), row["product"]))
    result = rows[offset:offset + limit]
    verified_services = {value.strip() for value in settings.BIGISUB_VERIFIED_SERVICES.split(",") if value.strip()}
    purchase_service_enabled = lambda name: bool(settings.BIGISUB_PURCHASES_ENABLED and name in verified_services)
    return {
        "products": result, "total": len(rows), "offset": offset, "limit": limit,
        "refreshed": refresh, "synced_at": synced_at, "provider_status": provider_status,
        "categories": [
            {"id": "data", "label": "Mobile Data", "status": provider_status.get("data", {}).get("status", "configured") if refresh else "configured", "purchase_enabled": purchase_service_enabled("data")},
            {"id": "airtime", "label": "Airtime", "status": provider_status.get("airtime", {}).get("status", "configured") if refresh else "configured", "purchase_enabled": purchase_service_enabled("airtime")},
            {"id": "cable", "label": "Cable TV and Decoder Subscriptions", "status": provider_status.get("cable", {}).get("status", "configured") if refresh else "configured", "purchase_enabled": purchase_service_enabled("cable")},
            {"id": "electricity", "label": "Electricity", "status": provider_status.get("electricity", {}).get("status", "configured") if refresh else "configured", "purchase_enabled": purchase_service_enabled("electricity")},
            {"id": "betting", "label": "Betting Wallet Funding", "status": provider_status.get("betting", {}).get("status", "configured") if refresh else "configured", "purchase_enabled": purchase_service_enabled("betting")},
            {"id": "smile", "label": "Smile Internet", "status": provider_status.get("smile", {}).get("status", "configured") if refresh else "configured", "purchase_enabled": purchase_service_enabled("smile")},
            {"id": "exam", "label": "Examination PINs", "status": provider_status.get("exam", {}).get("status", "configured") if refresh else "configured", "purchase_enabled": purchase_service_enabled("exam")},
            {"id": "recharge", "label": "Recharge PINs", "status": provider_status.get("recharge", {}).get("status", "configured") if refresh else "configured", "purchase_enabled": purchase_service_enabled("recharge")},
            {"id": "wallet_deposit", "label": "Wallet Deposit Charges", "status": "unavailable", "reason": "No product pricing configuration is approved."},
            {"id": "bank_withdrawal", "label": "Bank Withdrawal Charges", "status": "unavailable", "reason": "No product pricing configuration is approved."},
            {"id": "crypto", "label": "Cryptocurrency Exchange Fees", "status": "unavailable", "reason": "Merchant fee configuration is not verified."},
        ],
    }


@router.get("/admin/pricing/{product}")
def price_history(
    product: Product,
    before_version: int | None = Query(None, ge=1),
    admin: Admin = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    query = versions(product)
    if before_version is not None:
        query = query.where(ProductPriceVersion.version < before_version)
    return [details(row) for row in db.scalars(query.limit(100))]


@router.post("/admin/pricing/{product}", status_code=201)
def publish_price(
    product: Product, payload: PublishPrice, request: Request,
    admin: Admin = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    if payload.utility is not None and not product.startswith(f"bigisub.{payload.utility.service}."):
        raise HTTPException(422, "Product key must match its utility service.")
    latest = db.scalar(versions(product).limit(1))
    current_version = latest.version if latest is not None else 0
    if current_version != payload.previous_version:
        raise HTTPException(409, "Pricing changed. Reload the latest version.")
    row = ProductPriceVersion(
        product=product, version=current_version + 1,
        terms=payload.model_dump(exclude={"previous_version", "change_reason"}, mode="json"),
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Pricing changed. Reload the latest version.") from exc
    create_admin_audit_log(
        db, admin, "publish_price", "product_price", product, request=request,
        extra_data={"version": row.version, "previous_version": current_version,
                    "reason": payload.change_reason},
    )
    result = details(row)
    db.commit()
    return result


@router.post("/admin/pricing-bulk", status_code=201)
def publish_prices_bulk(
    payload: BulkPublish, request: Request,
    admin: Admin = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    """Publish a versioned batch atomically after optimistic-version checks."""
    new_rows = []
    ordered_items = sorted(payload.items, key=lambda item: item.product)
    for item in ordered_items:
        latest = db.scalar(versions(item.product).limit(1).with_for_update())
        current_version = latest.version if latest is not None else 0
        if current_version != item.previous_version:
            db.rollback()
            raise HTTPException(409, f"Pricing changed for {item.product}. Reload the catalogue.")
        new_rows.append(ProductPriceVersion(
            product=item.product, version=current_version + 1,
            terms=item.terms.model_dump(mode="json"),
        ))
    db.add_all(new_rows)
    try:
        db.flush()
        for row, item in zip(new_rows, ordered_items, strict=True):
            create_admin_audit_log(
                db, admin, "publish_price_bulk", "product_price", row.product, request=request,
                extra_data={"version": row.version, "previous_version": item.previous_version,
                            "reason": payload.reason},
            )
        result = [details(row) for row in new_rows]
        db.commit()
        return {"items": result, "updated": len(result)}
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Pricing changed during this batch. Reload the catalogue.") from exc


@router.post("/admin/pricing-deactivate-bulk", status_code=201)
def deactivate_prices_bulk(
    payload: BulkDeactivate, request: Request,
    admin: Admin = Depends(require_super_admin),
    db: Session = Depends(get_db),
):
    """Publish immutable inactive versions atomically, preserving prior terms."""
    items = sorted(payload.items, key=lambda item: item.product)
    if len({item.product for item in items}) != len(items):
        raise HTTPException(422, "Each product may appear only once.")
    new_rows = []
    for item in items:
        latest = db.scalar(versions(item.product).limit(1).with_for_update())
        if latest is None or latest.version != item.previous_version:
            db.rollback()
            raise HTTPException(409, f"Pricing changed for {item.product}. Reload the catalogue.")
        terms = dict(latest.terms)
        terms["active"] = False
        new_rows.append(ProductPriceVersion(product=item.product, version=latest.version + 1, terms=terms))
    try:
        db.add_all(new_rows)
        db.flush()
        for row, item in zip(new_rows, items, strict=True):
            create_admin_audit_log(
                db, admin, "deactivate_price_bulk", "product_price", row.product, request=request,
                extra_data={"version": row.version, "previous_version": item.previous_version,
                            "reason": payload.reason},
            )
        result = [details(row) for row in new_rows]
        db.commit()
        return {"items": result, "updated": len(result)}
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Pricing changed during this batch. Reload the catalogue.") from exc


@router.get("/pricing/{product}/quote")
def quote_price(
    product: Product, response: Response,
    face_value_kobo: int = Query(ge=1, le=10**15),
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    response.headers["Cache-Control"] = "no-store"
    row = db.scalar(versions(product).limit(1))
    if row is None or not row.terms["active"]:
        raise HTTPException(404, "Pricing is unavailable for this product.")
    terms = PriceTerms.model_validate(row.terms)
    if not terms.minimum_kobo <= face_value_kobo <= terms.maximum_kobo:
        raise HTTPException(422, "Amount is outside the product limits.")
    selling, total = terms.calculate(face_value_kobo)
    return {
        "product": product, "version": row.version, "currency": "NGN",
        "face_value_kobo": face_value_kobo, "selling_price_kobo": selling,
        "fee_kobo": terms.fee_kobo, "total_kobo": total,
        "minimum_kobo": terms.minimum_kobo, "maximum_kobo": terms.maximum_kobo,
    }
