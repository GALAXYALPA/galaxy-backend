"""Add BytID KYC attempts."""

import sqlalchemy as sa
from alembic import op


revision = "da80e3f42b19"
down_revision = "24a8373fa340"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "kyc_attempts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("provider_id", sa.Uuid(), unique=True, nullable=False),
        sa.Column("environment", sa.String(10), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("verification_url", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_kyc_attempts_user_id", "kyc_attempts", ["user_id"])


def downgrade() -> None:
    op.drop_table("kyc_attempts")
