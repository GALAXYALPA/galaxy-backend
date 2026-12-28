"""Add bounded reconciliation tracking for utility purchases.

Revision ID: c9a630f5d18b
Revises: b8f4c27d91a6
Create Date: 2026-12-28 01:00:00.000000
"""
from alembic import op
import sqlalchemy as sa

revision = "c9a630f5d18b"
down_revision = "b8f4c27d91a6"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("utility_intents", sa.Column("reconciliation_attempts", sa.Integer(), server_default="0", nullable=False))
    op.add_column("utility_intents", sa.Column("reconciliation_checked_at", sa.DateTime(timezone=True), nullable=True))
    op.create_index(
        "ix_utility_intents_reconciliation_due",
        "utility_intents",
        ["state", "reconciliation_checked_at", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("ix_utility_intents_reconciliation_due", table_name="utility_intents")
    op.drop_column("utility_intents", "reconciliation_checked_at")
    op.drop_column("utility_intents", "reconciliation_attempts")
