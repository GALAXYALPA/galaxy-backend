from datetime import datetime
from uuid import UUID

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base
from app.models.paystack import ProviderIdentifier


class TransactionPinAttempts(Base):
    __tablename__ = "transaction_pin_attempts"

    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    failures: Mapped[int] = mapped_column(Integer)
    window_started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    blocked_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PaystackBeneficiary(Base):
    __tablename__ = "paystack_beneficiaries"
    __table_args__ = (UniqueConstraint("user_id", "bank_code", "account_number"),)

    id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    bank_code: Mapped[str] = mapped_column(String(12))
    bank_name: Mapped[str] = mapped_column(String(180))
    account_number: Mapped[str] = mapped_column(String(10))
    account_name: Mapped[str] = mapped_column(String(180))
    ngn_approval_id: Mapped[UUID | None] = mapped_column(ForeignKey("admin_audit_logs.id"))
    kyc_attempt_id: Mapped[UUID | None] = mapped_column(ForeignKey("kyc_attempts.id"))
    ownership_review_status: Mapped[str] = mapped_column(
        String(24), nullable=False, default="pending_review", server_default="pending_review",
    )
    recipient_code: Mapped[str | None] = mapped_column(String(100), unique=True)
    recipient_id: Mapped[int | None] = mapped_column(ProviderIdentifier, unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class PaystackWithdrawal(Base):
    __tablename__ = "paystack_withdrawals"
    __table_args__ = (
        UniqueConstraint("user_id", "idempotency_key"),
        CheckConstraint("amount_kobo > 0 AND fee_kobo >= 0", name="ck_paystack_withdrawal_amount"),
    )

    reference: Mapped[str] = mapped_column(String(100), primary_key=True)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id"), index=True)
    beneficiary_id: Mapped[UUID] = mapped_column(ForeignKey("paystack_beneficiaries.id"))
    recipient_code: Mapped[str] = mapped_column(String(100))
    recipient_id: Mapped[int] = mapped_column(ProviderIdentifier)
    idempotency_key: Mapped[str] = mapped_column(String(100))
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    fee_kobo: Mapped[int] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(24))
    provider_status: Mapped[str | None] = mapped_column(String(24))
    provider_id: Mapped[int | None] = mapped_column(ProviderIdentifier, unique=True)
    transfer_code: Mapped[str | None] = mapped_column(String(100), unique=True)
    transaction_id: Mapped[UUID] = mapped_column(ForeignKey("transactions.id"), unique=True)
    refund_id: Mapped[UUID | None] = mapped_column(ForeignKey("transactions.id"), unique=True)
    checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), index=True)
    reconciliation_attempts: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
