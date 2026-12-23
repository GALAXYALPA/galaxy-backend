"""Durable, idempotent synchronization of documented BigiSub catalogues."""
from __future__ import annotations

import logging
from datetime import datetime, timezone

from sqlalchemy import select, text
from sqlalchemy.orm import Session

from app.bigisub.service import BigisubService
from app.models import BigisubCatalogueAlert, BigisubCatalogueProduct, BigisubCatalogueSync, ProductPriceVersion

logger = logging.getLogger(__name__)
SYNC_LOCK = "alpa:bigisub:catalogue-sync:v1"
SERVICE_CALLS = {
    "data": "get_data_plans",
    "cable": "get_cable_plans",
    "electricity": "get_electricity_providers",
    "exam": "get_result_checker_prices",
    "recharge": "get_recharge_pin_plans",
    "smile": "get_smile_plans",
    "betting": "get_betting_billers",
}


def _latest_prices(db: Session) -> dict[str, ProductPriceVersion]:
    return {
        row.product: row for row in db.scalars(
            select(ProductPriceVersion)
            .where(ProductPriceVersion.product.like("bigisub.%"))
            .distinct(ProductPriceVersion.product)
            .order_by(ProductPriceVersion.product, ProductPriceVersion.version.desc())
        )
    }


def _sync_result(run: BigisubCatalogueSync, *, locked: bool = False) -> dict:
    return {
        "id": run.id,
        "status": "already_running" if locked else run.status,
        "started_at": run.started_at,
        "completed_at": run.completed_at,
        "products_retrieved": run.retrieved_products,
        "products_created": run.created_products,
        "products_updated": run.updated_products,
        "products_unchanged": run.unchanged_products,
        "products_unavailable": run.unavailable_products,
        "products_awaiting_pricing": run.awaiting_pricing,
        "provider_status": run.provider_status,
        "provider_errors": run.provider_errors,
        "supplier_cost_changes": run.supplier_cost_changes,
    }


def synchronize_bigisub_catalogue(db: Session, *, category: str | None = None) -> dict:
    """Synchronize supplier rows under a PostgreSQL transaction-scoped lock.

    Supplier failures are recorded per service and never mark that service's
    saved rows unavailable. Successfully fetched services can be updated even
    when another service is unavailable. No price version or purchase is made.
    """
    if category and category not in SERVICE_CALLS:
        raise ValueError("Unsupported BigiSub catalogue category.")
    acquired = db.scalar(text("SELECT pg_try_advisory_xact_lock(hashtext(:key))"), {"key": SYNC_LOCK})
    if not acquired:
        db.rollback()
        return {"status": "already_running", "products_retrieved": 0, "products_created": 0,
                "products_updated": 0, "products_unchanged": 0, "products_unavailable": 0,
                "products_awaiting_pricing": 0, "provider_status": {}, "provider_errors": {},
                "supplier_cost_changes": []}

    from app.api.v1.routes.pricing import PriceTerms, _discovered_products, _provider_items

    started = datetime.now(timezone.utc)
    run = BigisubCatalogueSync(status="running", started_at=started)
    db.add(run)
    db.flush()
    provider_status: dict[str, dict] = {}
    provider_errors: dict[str, str] = {}
    seen_by_service: dict[str, set[str]] = {}
    cost_changes: list[dict] = []
    retrieved = created = updated = unchanged = 0
    service = BigisubService()
    selected = [category] if category else list(SERVICE_CALLS)

    for name in selected:
        try:
            response = getattr(service, SERVICE_CALLS[name])()
            items = _provider_items(name, response)
            mapped = []
            for item in items:
                discovered = _discovered_products(name, item)
                if not discovered:
                    raise ValueError("Provider returned a catalogue row that did not match the documented product schema.")
                mapped.extend(discovered)
            mapped_keys = [product["product"] for product in mapped]
            if len(mapped_keys) != len(set(mapped_keys)):
                raise ValueError("Provider catalogue contains duplicate product identifiers.")
        except (RuntimeError, ValueError, TypeError) as exc:
            provider_status[name] = {"status": "unavailable", "error": "Catalogue refresh failed."}
            provider_errors[name] = "Catalogue refresh failed."
            logger.warning("BigiSub catalogue provider unavailable service=%s error_type=%s", name, type(exc).__name__)
            continue

        provider_status[name] = {"status": "available", "error": None}
        seen: set[str] = set()
        retrieved += len(mapped)
        latest_prices = _latest_prices(db)
        for product_data in mapped:
            product_key = product_data["product"]
            provider_id = product_data.get("provider_product_id")
            if provider_id is None or not str(provider_id).strip():
                raise ValueError("Mapped catalogue product has no provider identifier.")
            provider_id = str(provider_id).strip()[:100]
            utility = product_data["utility"]
            # Provider identifiers can be scoped to a parent provider. Keep the
            # cable provider in the key and preserve electricity meter variants.
            variant = str(utility.get("code") if name == "cable" else
                          utility.get("meter_type") if name == "electricity" else "default")[:80]
            seen.add(product_key)
            row = db.scalar(select(BigisubCatalogueProduct).where(
                BigisubCatalogueProduct.product == product_key,
            ).with_for_update())
            prior_cost = row.provider_cost_kobo if row else None
            snapshot = {
                "service": name,
                "provider_product_id": provider_id,
                "variant_key": variant,
                "utility": utility,
                "provider_metadata": product_data.get("provider_metadata") or {},
                "provider_cost_kobo": product_data.get("provider_cost_kobo"),
                "face_value_kobo": product_data.get("face_value_kobo"),
                "minimum_kobo": product_data.get("minimum_kobo"),
                "maximum_kobo": product_data.get("maximum_kobo"),
                "provider_available": bool(product_data.get("provider_available")),
                "provider_disabled": bool(product_data.get("provider_disabled")),
                "unavailable_reason": product_data.get("provider_unavailable_reason"),
            }
            if row is None:
                row = BigisubCatalogueProduct(product=product_key, last_seen_at=started, **snapshot)
                db.add(row)
                created += 1
            else:
                changed = any(getattr(row, key) != value for key, value in snapshot.items())
                if changed:
                    updated += 1
                    for key, value in snapshot.items():
                        setattr(row, key, value)
                    row.updated_at = started
                else:
                    unchanged += 1
                row.last_seen_at = started

            new_cost = product_data.get("provider_cost_kobo")
            price_row = latest_prices.get(product_key)
            if row is not None and new_cost != prior_cost:
                selling = total = None
                requires_review = False
                if price_row:
                    terms = PriceTerms.model_validate(price_row.terms)
                    selling, total = terms.calculate(terms.minimum_kobo)
                    requires_review = bool(new_cost is not None and
                                           (new_cost > selling or total < new_cost + terms.minimum_profit_kobo))
                cost_changes.append({"product": product_key, "previous_cost_kobo": prior_cost,
                                     "current_cost_kobo": new_cost, "approved_selling_price_kobo": selling,
                                     "requires_review": requires_review})
            if (row is not None and new_cost is not None and (prior_cost is None or new_cost > prior_cost)
                    and price_row):
                terms = PriceTerms.model_validate(price_row.terms)
                selling, total = terms.calculate(terms.minimum_kobo)
                if new_cost > selling or total < new_cost + terms.minimum_profit_kobo:
                    event_key = f"{product_key}:{run.id}:{prior_cost if prior_cost is not None else 'unknown'}:{new_cost}"
                    if db.scalar(select(BigisubCatalogueAlert.id).where(BigisubCatalogueAlert.event_key == event_key)) is None:
                        alert = BigisubCatalogueAlert(
                            event_key=event_key, product=product_key,
                            title="BigiSub supplier cost increased",
                            message=f"Supplier cost for {product_key} rose above its approved selling terms. Review the product before it is sold.",
                            old_supplier_cost_kobo=prior_cost, new_supplier_cost_kobo=new_cost,
                            approved_selling_price_kobo=selling,
                        )
                        db.add(alert)

        seen_by_service[name] = seen
        if not items:
            provider_status[name] = {"status": "available_empty", "error": None}

    # Only a successful service response can mark absent rows unavailable.
    for name, seen in seen_by_service.items():
        for row in db.scalars(select(BigisubCatalogueProduct).where(
            BigisubCatalogueProduct.service == name,
            BigisubCatalogueProduct.provider_available.is_(True),
        ).with_for_update()):
            if row.product not in seen:
                row.provider_available = False
                row.unavailable_reason = "Not returned by the most recent successful supplier catalogue response."
                row.updated_at = datetime.now(timezone.utc)
                updated += 1

    latest_prices = _latest_prices(db)
    product_rows = list(db.scalars(select(BigisubCatalogueProduct)))
    awaiting_pricing = 0
    for row in product_rows:
        price = latest_prices.get(row.product)
        if price is None or not bool(price.terms.get("active")):
            awaiting_pricing += 1
    unavailable = sum(1 for row in product_rows if not row.provider_available or row.provider_disabled)
    successful = sum(1 for state in provider_status.values() if state["status"] in {"available", "available_empty"})
    status = "success" if successful == len(selected) else "partial" if successful else "failed"
    completed = datetime.now(timezone.utc)
    run.status = status
    run.completed_at = completed
    run.retrieved_products = retrieved
    run.created_products = created
    run.updated_products = updated
    run.unchanged_products = unchanged
    run.unavailable_products = unavailable
    run.awaiting_pricing = awaiting_pricing
    run.provider_status = provider_status
    run.provider_errors = provider_errors
    run.supplier_cost_changes = cost_changes
    db.commit()
    logger.info("BigiSub catalogue sync status=%s retrieved=%d created=%d updated=%d unchanged=%d unavailable=%d provider_errors=%d",
                status, retrieved, created, updated, unchanged, unavailable, len(provider_errors))
    return _sync_result(run)
