"""Persist Topify sandbox account ownership and deposit reconciliation state.

Revision ID: c1d4a8b7e2f9
Revises: f20a91c3d27b
"""
from alembic import op
import sqlalchemy as sa


revision = "c1d4a8b7e2f9"
down_revision = "f20a91c3d27b"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "topify_virtual_accounts",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("wallet_id", sa.Uuid(), sa.ForeignKey("wallets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("mode", sa.String(4), nullable=False, server_default="test"),
        sa.Column("customer_code", sa.String(120), nullable=False),
        sa.Column("bank_code", sa.String(20), nullable=False),
        sa.Column("provider", sa.String(40), nullable=False),
        sa.Column("account_number", sa.String(20), nullable=False),
        sa.Column("bank_name", sa.String(150), nullable=False),
        sa.Column("account_name", sa.String(255), nullable=False),
        sa.Column("status", sa.String(20), nullable=False, server_default="active"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("mode", "user_id", "bank_code", name="uq_topify_user_bank_mode"),
        sa.UniqueConstraint("mode", "account_number", name="uq_topify_account_number_mode"),
        sa.UniqueConstraint("mode", "customer_code", "bank_code", name="uq_topify_customer_bank_mode"),
        sa.CheckConstraint("mode = 'test'", name="ck_topify_account_test_only"),
        sa.CheckConstraint("status IN ('active','pending','failed')", name="ck_topify_account_status"),
    )
    op.create_table(
        "topify_deposits",
        sa.Column("reference", sa.String(120), primary_key=True),
        sa.Column("mode", sa.String(4), nullable=False, server_default="test"),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id")),
        sa.Column("wallet_id", sa.Uuid(), sa.ForeignKey("wallets.id")),
        sa.Column("customer_code", sa.String(120)),
        sa.Column("account_number", sa.String(20)),
        sa.Column("provider_reference", sa.String(120)),
        sa.Column("amount_kobo", sa.BigInteger(), nullable=False),
        sa.Column("fee_kobo", sa.BigInteger(), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("status", sa.String(24), nullable=False, server_default="pending_verification"),
        sa.Column("transaction_id", sa.Uuid(), sa.ForeignKey("transactions.id"), unique=True),
        sa.Column("attempts", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("next_attempt", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("provider_reference", name="uq_topify_provider_reference"),
        sa.CheckConstraint("mode = 'test'", name="ck_topify_deposit_test_only"),
        sa.CheckConstraint("amount_kobo > 0 AND fee_kobo >= 0 AND fee_kobo <= amount_kobo", name="ck_topify_amount_fee"),
        sa.CheckConstraint(
            "status IN ('unknown_account','pending_verification','verified_hold','credited','failed','review_required')",
            name="ck_topify_deposit_status",
        ),
    )
    op.create_index("ix_topify_deposit_due", "topify_deposits", ["status", "next_attempt"])
    op.create_index("ix_topify_deposit_user", "topify_deposits", ["user_id", "created_at"])


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM topify_deposits) OR EXISTS (SELECT 1 FROM topify_virtual_accounts) THEN
                RAISE EXCEPTION 'Topify records must be retained';
            END IF;
        END $$;
    """)
    op.drop_index("ix_topify_deposit_user", table_name="topify_deposits")
    op.drop_index("ix_topify_deposit_due", table_name="topify_deposits")
    op.drop_table("topify_deposits")
    op.drop_table("topify_virtual_accounts")
