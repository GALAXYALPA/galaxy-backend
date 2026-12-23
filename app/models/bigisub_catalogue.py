from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DateTime, ForeignKey, Index, Integer, JSON, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class BigisubCatalogueProduct(Base):
    __tablename__ = "bigisub_catalogue_products"
    __table_args__ = (
        UniqueConstraint("service", "provider_product_id", "variant_key", name="uq_big_catalogue_provider_variant"),
        Index("ix_big_catalogue_service_available", "service", "provider_available"),
    )

    product: Mapped[str] = mapped_column(String(100), primary_key=True)
    service: Mapped[str] = mapped_column(String(30), nullable=False)
    provider_product_id: Mapped[str] = mapped_column(String(100), nullable=False)
    variant_key: Mapped[str] = mapped_column(String(80), nullable=False, default="default")
    utility: Mapped[dict] = mapped_column(JSON, nullable=False)
    provider_metadata: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    provider_cost_kobo: Mapped[int | None] = mapped_column(BigInteger)
    face_value_kobo: Mapped[int | None] = mapped_column(BigInteger)
    minimum_kobo: Mapped[int | None] = mapped_column(BigInteger)
    maximum_kobo: Mapped[int | None] = mapped_column(BigInteger)
    provider_available: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    provider_disabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    unavailable_reason: Mapped[str | None] = mapped_column(String(300))
    last_seen_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class BigisubCatalogueSync(Base):
    __tablename__ = "bigisub_catalogue_syncs"
    __table_args__ = (Index("ix_big_catalogue_sync_completed", "completed_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    status: Mapped[str] = mapped_column(String(20), nullable=False)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    completed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    retrieved_products: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_products: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    updated_products: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unchanged_products: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    unavailable_products: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    awaiting_pricing: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    provider_status: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    provider_errors: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    supplier_cost_changes: Mapped[list] = mapped_column(JSON, nullable=False, default=list)


class BigisubCatalogueAlert(Base):
    __tablename__ = "bigisub_catalogue_alerts"
    __table_args__ = (Index("ix_big_catalogue_alert_unread", "read_at", "created_at"),)

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    event_key: Mapped[str] = mapped_column(String(200), nullable=False, unique=True)
    product: Mapped[str] = mapped_column(String(100), ForeignKey("bigisub_catalogue_products.product", ondelete="RESTRICT"), nullable=False)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    message: Mapped[str] = mapped_column(String(500), nullable=False)
    old_supplier_cost_kobo: Mapped[int | None] = mapped_column(BigInteger)
    new_supplier_cost_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    approved_selling_price_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
    read_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
