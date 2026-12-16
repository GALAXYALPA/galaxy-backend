from datetime import datetime
from decimal import Decimal
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class MonnifyDeposit(Base):
    __tablename__ = "monnify_deposits"
    __table_args__ = (
        CheckConstraint("amount > 0", name="ck_monnify_deposit_amount"),
        CheckConstraint("currency = 'NGN'", name="ck_monnify_deposit_currency"),
        CheckConstraint(
            "(status = 'released' AND transaction_id IS NOT NULL) OR "
            "(status IN ('held', 'reversed') AND transaction_id IS NULL)",
            name="ck_monnify_deposit_release",
        ),
    )

    reference: Mapped[str] = mapped_column(String(100), primary_key=True)
    account_id: Mapped[UUID] = mapped_column(ForeignKey("monnify_accounts.id"), index=True)
    amount: Mapped[Decimal] = mapped_column(Numeric(20, 2))
    currency: Mapped[str] = mapped_column(String(10))
    status: Mapped[str] = mapped_column(String(20))
    transaction_id: Mapped[UUID | None] = mapped_column(ForeignKey("transactions.id"), unique=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    released_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
