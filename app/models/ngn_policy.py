from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, SmallInteger, func
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.database.base import Base


class NgnVerificationPolicy(Base):
    """Singleton override for the optional NGN BytID requirement."""

    __tablename__ = "ngn_verification_policy"
    __table_args__ = (CheckConstraint("id = 1", name="ck_ngn_policy_singleton"),)

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True, default=1, autoincrement=False)
    require_bytid: Mapped[bool] = mapped_column(Boolean, nullable=False)
    updated_by_admin_id: Mapped[UUID | None] = mapped_column(
        UUID(as_uuid=True), ForeignKey("admins.id", ondelete="SET NULL"), nullable=True,
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False,
    )
