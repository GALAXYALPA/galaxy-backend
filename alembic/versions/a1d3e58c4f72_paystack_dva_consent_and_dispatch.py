"""Persist Paystack DVA consent and safe dispatch state.

Revision ID: a1d3e58c4f72
Revises: c4f7a1920d31
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "a1d3e58c4f72"
down_revision: Union[str, Sequence[str], None] = "c4f7a1920d31"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # A consent record can be durable before the first provider customer call.
    # A null customer code means consent is recorded and customer provisioning
    # has not yet completed. Existing records remain intact.
    op.alter_column("paystack_virtual_accounts", "customer_code", existing_type=sa.String(length=100), nullable=True)
    op.add_column("paystack_virtual_accounts", sa.Column("consent_version", sa.String(length=32), nullable=True))
    op.add_column("paystack_virtual_accounts", sa.Column("consented_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("paystack_virtual_accounts", sa.Column("dispatch_started_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("paystack_virtual_accounts", sa.Column("last_reconciled_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column(
        "paystack_virtual_accounts",
        sa.Column("dispatch_attempts", sa.Integer(), server_default="0", nullable=False),
    )
    # Any old pending row may represent a request that reached Paystack before
    # the application lost its response. Mark it as uncertain so a retry never
    # blindly creates a second account. Reconciliation can still discover it.
    op.execute(sa.text("""
        UPDATE paystack_virtual_accounts
        SET dispatch_started_at = now(), dispatch_attempts = 1
        WHERE status = 'pending'
    """))
    op.create_check_constraint(
        "ck_paystack_dva_consent_pair",
        "paystack_virtual_accounts",
        "(consent_version IS NULL AND consented_at IS NULL) OR "
        "(consent_version = 'paystack-dva-v1' AND consented_at IS NOT NULL)",
    )
    op.create_check_constraint(
        "ck_paystack_dva_dispatch_attempts",
        "paystack_virtual_accounts",
        "dispatch_attempts >= 0",
    )


def downgrade() -> None:
    op.drop_constraint("ck_paystack_dva_dispatch_attempts", "paystack_virtual_accounts", type_="check")
    op.drop_constraint("ck_paystack_dva_consent_pair", "paystack_virtual_accounts", type_="check")
    op.drop_column("paystack_virtual_accounts", "dispatch_attempts")
    op.drop_column("paystack_virtual_accounts", "last_reconciled_at")
    op.drop_column("paystack_virtual_accounts", "dispatch_started_at")
    op.drop_column("paystack_virtual_accounts", "consented_at")
    op.drop_column("paystack_virtual_accounts", "consent_version")
    op.alter_column("paystack_virtual_accounts", "customer_code", existing_type=sa.String(length=100), nullable=False)
