import uuid
from datetime import datetime

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class TopifyVirtualAccount(Base):
    __tablename__ = "topify_virtual_accounts"
    __table_args__ = (
        UniqueConstraint("mode", "user_id", "bank_code", name="uq_topify_user_bank_mode"),
        UniqueConstraint("mode", "account_number", name="uq_topify_account_number_mode"),
        UniqueConstraint("mode", "customer_code", "bank_code", name="uq_topify_customer_bank_mode"),
        CheckConstraint("mode = 'test'", name="ck_topify_account_test_only"),
        CheckConstraint("status IN ('active','pending','failed')", name="ck_topify_account_status"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    user_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    wallet_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("wallets.id", ondelete="CASCADE"), nullable=False)
    mode: Mapped[str] = mapped_column(String(4), nullable=False, default="test")
    customer_code: Mapped[str] = mapped_column(String(120), nullable=False)
    bank_code: Mapped[str] = mapped_column(String(20), nullable=False)
    provider: Mapped[str] = mapped_column(String(40), nullable=False)
    account_number: Mapped[str] = mapped_column(String(20), nullable=False)
    bank_name: Mapped[str] = mapped_column(String(150), nullable=False)
    account_name: Mapped[str] = mapped_column(String(255), nullable=False)
    status: Mapped[str] = mapped_column(String(20), nullable=False, default="active")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False)


class TopifyDeposit(Base):
    __tablename__ = "topify_deposits"
    __table_args__ = (
        CheckConstraint("mode = 'test'", name="ck_topify_deposit_test_only"),
        CheckConstraint("amount_kobo > 0 AND fee_kobo >= 0 AND fee_kobo <= amount_kobo", name="ck_topify_amount_fee"),
        CheckConstraint(
            "status IN ('unknown_account','pending_verification','verified_hold','credited','failed','review_required')",
            name="ck_topify_deposit_status",
        ),
        UniqueConstraint("provider_reference", name="uq_topify_provider_reference"),
    )

    reference: Mapped[str] = mapped_column(String(120), primary_key=True)
    mode: Mapped[str] = mapped_column(String(4), nullable=False, default="test")
    user_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("users.id"))
    wallet_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("wallets.id"))
    customer_code: Mapped[str | None] = mapped_column(String(120))
    account_number: Mapped[str | None] = mapped_column(String(20))
    provider_reference: Mapped[str | None] = mapped_column(String(120))
    amount_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    fee_kobo: Mapped[int] = mapped_column(BigInteger, nullable=False)
    fingerprint: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(24), nullable=False, default="pending_verification")
    transaction_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("transactions.id"), unique=True)
    attempts: Mapped[int] = mapped_column(BigInteger, nullable=False, default=0, server_default="0")
    next_attempt: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now(), nullable=False)
