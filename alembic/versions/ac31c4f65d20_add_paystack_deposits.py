"""Add Paystack customer, account, deposit and webhook records."""

from alembic import op
import sqlalchemy as sa


revision = "ac31c4f65d20"
down_revision = "f81a62de093c"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "paystack_customers",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("mode", sa.String(4), primary_key=True),
        sa.Column("email", sa.String(255), nullable=False),
        sa.Column("code", sa.String(100)),
        sa.Column("provider_id", sa.Numeric(20, 0)),
        sa.UniqueConstraint("mode", "code"),
        sa.UniqueConstraint("mode", "provider_id"),
        sa.UniqueConstraint("mode", "email"),
    )
    op.create_table(
        "paystack_virtual_accounts",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), primary_key=True),
        sa.Column("mode", sa.String(4), primary_key=True),
        sa.Column("customer_code", sa.String(100), nullable=False),
        sa.Column("provider_id", sa.Numeric(20, 0)),
        sa.Column("number", sa.String(10)),
        sa.Column("bank_name", sa.String(150)),
        sa.Column("bank_slug", sa.String(80)),
        sa.Column("status", sa.String(20), nullable=False),
        sa.UniqueConstraint("mode", "provider_id"),
        sa.UniqueConstraint("mode", "bank_slug", "number"),
    )
    op.create_table(
        "paystack_deposits",
        sa.Column("reference", sa.String(100), primary_key=True),
        sa.Column("mode", sa.String(4), nullable=False),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("wallet_id", sa.Uuid(), sa.ForeignKey("wallets.id"), nullable=False),
        sa.Column("customer_code", sa.String(100), nullable=False),
        sa.Column("provider_id", sa.Numeric(20, 0)),
        sa.Column("amount_kobo", sa.BigInteger(), nullable=False),
        sa.Column("source", sa.String(20), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("review", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("idempotency_key", sa.String(100)),
        sa.Column("channels", sa.String(80)),
        sa.Column("checkout_url", sa.String(600)),
        sa.Column("transaction_id", sa.Uuid(), sa.ForeignKey("transactions.id"), unique=True),
        sa.Column("adjustment_id", sa.Uuid(), sa.ForeignKey("transactions.id"), unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.UniqueConstraint("mode", "provider_id"),
        sa.UniqueConstraint("mode", "user_id", "idempotency_key"),
        sa.CheckConstraint("amount_kobo > 0", name="ck_paystack_positive_amount"),
        sa.CheckConstraint("mode IN ('live', 'test')", name="ck_paystack_deposit_mode"),
    )
    op.create_table(
        "paystack_events",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("mode", sa.String(4), nullable=False),
        sa.Column("fingerprint", sa.String(64), nullable=False),
        sa.Column("kind", sa.String(50), nullable=False),
        sa.Column("reference", sa.String(100)),
        sa.Column("provider_id", sa.Numeric(20, 0)),
        sa.Column("customer_id", sa.Numeric(20, 0)),
        sa.Column("customer_code", sa.String(100)),
        sa.Column("processed", sa.Boolean(), server_default=sa.false(), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default="0", nullable=False),
        sa.Column("retry_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("mode", "fingerprint"),
    )
    op.create_index("ix_paystack_deposits_user_id", "paystack_deposits", ["user_id"])
    op.create_index("ix_paystack_deposits_wallet_id", "paystack_deposits", ["wallet_id"])
    op.create_index("ix_paystack_deposits_checked_at", "paystack_deposits", ["checked_at"])
    op.create_index("ix_paystack_events_reference", "paystack_events", ["reference"])
    op.create_index("ix_paystack_events_provider_id", "paystack_events", ["provider_id"])
    op.create_index("ix_paystack_events_retry_at", "paystack_events", ["retry_at"])


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            LOCK TABLE paystack_customers, paystack_virtual_accounts, paystack_deposits,
                paystack_events IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM paystack_customers) OR
               EXISTS (SELECT 1 FROM paystack_virtual_accounts) OR
               EXISTS (SELECT 1 FROM paystack_deposits) OR
               EXISTS (SELECT 1 FROM paystack_events) THEN
                RAISE EXCEPTION 'Cannot downgrade while Paystack records exist';
            END IF;
        END $$;
    """)
    op.drop_table("paystack_events")
    op.drop_table("paystack_deposits")
    op.drop_table("paystack_virtual_accounts")
    op.drop_table("paystack_customers")
