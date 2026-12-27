from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, Boolean, CheckConstraint, DateTime, ForeignKey, Integer, Numeric, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TypeDecorator

from app.database.base import Base


class ProviderIdentifier(TypeDecorator):
    # Paystack transaction identifiers are unsigned 64-bit values.
    impl = Numeric(20, 0)
    cache_ok = True

    def process_result_value(self, value, dialect):
        return int(value) if value is not None else None


class PaystackCustomer(Base):
    __tablename__ = "paystack_customers"
    __table_args__ = (
        UniqueConstraint("mode", "code"),
        UniqueConstraint("mode", "provider_id"),
        UniqueConstraint("mode", "email"),
    )

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    mode: Mapped[str] = mapped_column(String(4), primary_key=True)
    email: Mapped[str] = mapped_column(String(255))
    code: Mapped[str | None] = mapped_column(String(100))
    provider_id: Mapped[int | None] = mapped_column(ProviderIdentifier)


class PaystackVirtualAccount(Base):
    __tablename__ = "paystack_virtual_accounts"
    __table_args__ = (
        UniqueConstraint("mode", "provider_id"),
        UniqueConstraint("mode", "bank_slug", "number"),
        CheckConstraint(
            "(consent_version IS NULL AND consented_at IS NULL) OR "
            "(consent_version = 'paystack-dva-v1' AND consented_at IS NOT NULL)",
            name="ck_paystack_dva_consent_pair",
        ),
        CheckConstraint("dispatch_attempts >= 0", name="ck_paystack_dva_dispatch_attempts"),
    )

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), primary_key=True)
    mode: Mapped[str] = mapped_column(String(4), primary_key=True)
    customer_code: Mapped[str | None] = mapped_column(String(100), nullable=True)
    provider_id: Mapped[int | None] = mapped_column(ProviderIdentifier)
    number: Mapped[str | None] = mapped_column(String(10))
    bank_name: Mapped[str | None] = mapped_column(String(150))
    account_name: Mapped[str | None] = mapped_column(String(255))
    bank_slug: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(20))
    consent_version: Mapped[str | None] = mapped_column(String(32))
    consented_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dispatch_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_reconciled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    dispatch_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")


class PaystackDeposit(Base):
    __tablename__ = "paystack_deposits"
    __table_args__ = (
        UniqueConstraint("mode", "provider_id"),
        UniqueConstraint("mode", "user_id", "idempotency_key"),
        CheckConstraint("amount_kobo > 0", name="ck_paystack_positive_amount"),
        CheckConstraint("mode IN ('live', 'test')", name="ck_paystack_deposit_mode"),
    )

    reference: Mapped[str] = mapped_column(String(100), primary_key=True)
    mode: Mapped[str] = mapped_column(String(4))
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    wallet_id: Mapped[UUID] = mapped_column(ForeignKey("wallets.id"), index=True)
    customer_code: Mapped[str] = mapped_column(String(100))
    provider_id: Mapped[int | None] = mapped_column(ProviderIdentifier)
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    provider_fee_kobo: Mapped[int | None] = mapped_column(BigInteger)
    source: Mapped[str] = mapped_column(String(20))
    status: Mapped[str] = mapped_column(String(24))
    review: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    idempotency_key: Mapped[str | None] = mapped_column(String(100))
    channels: Mapped[str | None] = mapped_column(String(80))
    checkout_url: Mapped[str | None] = mapped_column(String(600))
    transaction_id: Mapped[UUID | None] = mapped_column(ForeignKey("transactions.id"), unique=True)
    adjustment_id: Mapped[UUID | None] = mapped_column(ForeignKey("transactions.id"), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)


class PaystackEvent(Base):
    __tablename__ = "paystack_events"
    __table_args__ = (UniqueConstraint("mode", "fingerprint"),)

    id: Mapped[UUID] = mapped_column(primary_key=True)
    mode: Mapped[str] = mapped_column(String(4))
    fingerprint: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(50))
    reference: Mapped[str | None] = mapped_column(String(100), index=True)
    provider_id: Mapped[int | None] = mapped_column(ProviderIdentifier, index=True)
    customer_id: Mapped[int | None] = mapped_column(ProviderIdentifier)
    customer_code: Mapped[str | None] = mapped_column(String(100))
    processed: Mapped[bool] = mapped_column(Boolean, default=False, server_default="false")
    attempts: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    retry_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
