import uuid
from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class FinanceAccount(Base):
    __tablename__ = "finance_accounts"

    code: Mapped[str] = mapped_column(String(40), primary_key=True)


class FinanceJournal(Base):
    __tablename__ = "finance_journals"

    reference: Mapped[str] = mapped_column(String(120), primary_key=True)
    kind: Mapped[str] = mapped_column(String(40))
    description: Mapped[str] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(String(40))
    reverses: Mapped[str | None] = mapped_column(ForeignKey("finance_journals.reference"), unique=True)
    posted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class FinanceEntry(Base):
    __tablename__ = "finance_entries"

    journal: Mapped[str] = mapped_column(
        ForeignKey("finance_journals.reference", deferrable=True, initially="DEFERRED"), primary_key=True,
    )
    account: Mapped[str] = mapped_column(ForeignKey("finance_accounts.code"), primary_key=True)
    signed_kobo: Mapped[int] = mapped_column(BigInteger)


class FinanceRequest(Base):
    __tablename__ = "finance_requests"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    kind: Mapped[str] = mapped_column(String(30))
    amount_kobo: Mapped[int] = mapped_column(BigInteger)
    description: Mapped[str] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(String(40))
    evidence: Mapped[str | None] = mapped_column(String(150))
    state: Mapped[str] = mapped_column(String(30))
    requester: Mapped[uuid.UUID] = mapped_column(ForeignKey("admins.id"))
    reviewer: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("admins.id"))
    decision_reason: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
