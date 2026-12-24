"""Add an auditable optional NGN BytID policy override.

Revision ID: c4f7a1920d31
Revises: 9da4dedff7aa
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql


revision: str = "c4f7a1920d31"
down_revision: Union[str, Sequence[str], None] = "9da4dedff7aa"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "paystack_beneficiaries",
        sa.Column("ownership_review_status", sa.String(length=24), server_default="pending_review", nullable=False),
    )
    op.execute(sa.text("""
        UPDATE paystack_beneficiaries
        SET ownership_review_status = 'verified'
        WHERE recipient_code IS NOT NULL AND recipient_id IS NOT NULL AND ngn_approval_id IS NOT NULL
    """))
    op.create_table(
        "ngn_verification_policy",
        sa.Column("id", sa.SmallInteger(), primary_key=True, autoincrement=False),
        sa.Column("require_bytid", sa.Boolean(), nullable=False),
        sa.Column("updated_by_admin_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("id = 1", name="ck_ngn_policy_singleton"),
        sa.ForeignKeyConstraint(["updated_by_admin_id"], ["admins.id"], ondelete="SET NULL"),
    )


def downgrade() -> None:
    op.drop_table("ngn_verification_policy")
    op.drop_column("paystack_beneficiaries", "ownership_review_status")
