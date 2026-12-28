import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, ForeignKeyConstraint, Integer, JSON, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class UtilityIntent(Base):
    __tablename__ = "utility_intents"
    __table_args__ = (
        ForeignKeyConstraint(["product", "price_version"],
                             ["product_price_versions.product", "product_price_versions.version"]),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id"))
    product: Mapped[str] = mapped_column(String(100))
    price_version: Mapped[int]
    recipient: Mapped[str] = mapped_column(String(64))
    face_kobo: Mapped[int] = mapped_column(BigInteger)
    cost_kobo: Mapped[int] = mapped_column(BigInteger)
    selling_kobo: Mapped[int] = mapped_column(BigInteger)
    fee_kobo: Mapped[int] = mapped_column(BigInteger)
    state: Mapped[str] = mapped_column(String(20))
    provider_id: Mapped[str | None] = mapped_column(String(120), unique=True)
    wallet_transaction: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("transactions.id"), unique=True)
    refund_transaction: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("transactions.id"), unique=True)
    fulfillment: Mapped[dict | None] = mapped_column(JSON)
    reconciliation_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    reconciliation_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))

    @property
    def total(self) -> int:
        return self.selling_kobo + self.fee_kobo
