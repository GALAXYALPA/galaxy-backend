"""Add a durable Monnify deposit and hold ledger."""

from alembic import op
import sqlalchemy as sa


revision = "f81a62de093c"
down_revision = "da80e3f42b19"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "monnify_deposits",
        sa.Column("reference", sa.String(100), primary_key=True),
        sa.Column("account_id", sa.Uuid(), sa.ForeignKey("monnify_accounts.id"), nullable=False),
        sa.Column("amount", sa.Numeric(20, 2), nullable=False),
        sa.Column("currency", sa.String(10), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("transaction_id", sa.Uuid(), sa.ForeignKey("transactions.id"), unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("released_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("amount > 0", name="ck_monnify_deposit_amount"),
        sa.CheckConstraint("currency = 'NGN'", name="ck_monnify_deposit_currency"),
        sa.CheckConstraint(
            "(status = 'released' AND transaction_id IS NOT NULL) OR "
            "(status IN ('held', 'reversed') AND transaction_id IS NULL)",
            name="ck_monnify_deposit_release",
        ),
    )
    op.create_index("ix_monnify_deposits_account_id", "monnify_deposits", ["account_id"])


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            LOCK TABLE monnify_deposits IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM monnify_deposits) THEN
                RAISE EXCEPTION 'Cannot downgrade while Monnify deposit records exist';
            END IF;
        END $$;
    """)
    op.drop_table("monnify_deposits")
