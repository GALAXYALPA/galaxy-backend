"""Bound Paystack withdrawal reconciliation retries.

Revision ID: b8f4c27d91a6
Revises: a1d3e58c4f72
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "b8f4c27d91a6"
down_revision: Union[str, Sequence[str], None] = "a1d3e58c4f72"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "paystack_withdrawals",
        sa.Column("reconciliation_attempts", sa.Integer(), server_default="0", nullable=False),
    )


def downgrade() -> None:
    op.drop_column("paystack_withdrawals", "reconciliation_attempts")
