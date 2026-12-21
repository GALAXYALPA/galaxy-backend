from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.admin import require_super_admin
from app.auth.dependencies import get_current_user
from app.database.database import get_db
from app.bigisub.catalogue import AMOUNT_SERVICES, UtilityProduct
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
        if self.selling_price_kobo is not None and (self.fixed_markup_kobo or self.markup_bps):
            raise ValueError("Set either an explicit selling price or a markup.")
        if self.promotion_active:
            if (self.promotion_price_kobo is None or self.promotion_starts_at is None
                    or self.promotion_expires_at is None):
                raise ValueError("An active promotion needs price, start, and expiry values.")
            start = self.promotion_starts_at
            expiry = self.promotion_expires_at
            if start.tzinfo is None or expiry.tzinfo is None or start >= expiry:
                raise ValueError("Promotion dates must include a timezone and start before expiry.")
            cost = self.provider_cost_kobo or (
                self.minimum_kobo + (self.utility.provider_fee_kobo if self.utility else 0)
            )
            normal = self.selling_price_kobo
            if normal is None:
                normal = cost + self.fixed_markup_kobo + (cost * self.markup_bps + 5_000) // 10_000
            if self.promotion_price_kobo < cost or self.promotion_price_kobo > normal:
                raise ValueError("Promotional price must remain between provider cost and regular selling price.")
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
        terms=payload.model_dump(exclude={"previous_version"}, mode="json"),
    )
    db.add(row)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Pricing changed. Reload the latest version.") from exc
    create_admin_audit_log(
        db, admin, "publish_price", "product_price", product, request=request,
        extra_data={"version": row.version, "previous_version": current_version},
    )
    result = details(row)
    db.commit()
    return result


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
