"""Add Paystack withdrawal intents, beneficiaries and PIN throttling."""

import sqlalchemy as sa
from alembic import op


revision = "d94b08a346cf"
down_revision = "ac31c4f65d20"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "transaction_pin_attempts",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("failures", sa.Integer(), nullable=False),
        sa.Column("window_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("blocked_until", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "paystack_beneficiaries",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("bank_code", sa.String(12), nullable=False),
        sa.Column("bank_name", sa.String(180), nullable=False),
        sa.Column("account_number", sa.String(10), nullable=False),
        sa.Column("account_name", sa.String(180), nullable=False),
        sa.Column("kyc_attempt_id", sa.Uuid(), sa.ForeignKey("kyc_attempts.id"), nullable=True),
        sa.Column("recipient_code", sa.String(100), unique=True),
        sa.Column("recipient_id", sa.Numeric(20, 0), unique=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("user_id", "bank_code", "account_number"),
    )
    op.create_table(
        "paystack_withdrawals",
        sa.Column("reference", sa.String(100), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("beneficiary_id", sa.Uuid(), sa.ForeignKey("paystack_beneficiaries.id"), nullable=False),
        sa.Column("recipient_code", sa.String(100), nullable=False),
        sa.Column("recipient_id", sa.Numeric(20, 0), nullable=False),
        sa.Column("idempotency_key", sa.String(100), nullable=False),
        sa.Column("amount_kobo", sa.BigInteger(), nullable=False),
        sa.Column("fee_kobo", sa.BigInteger(), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("provider_status", sa.String(24), nullable=True),
        sa.Column("provider_id", sa.Numeric(20, 0), unique=True),
        sa.Column("transfer_code", sa.String(100), unique=True),
        sa.Column("transaction_id", sa.Uuid(), sa.ForeignKey("transactions.id"), unique=True, nullable=False),
        sa.Column("refund_id", sa.Uuid(), sa.ForeignKey("transactions.id"), unique=True, nullable=True),
        sa.Column("checked_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.UniqueConstraint("user_id", "idempotency_key"),
        sa.CheckConstraint("amount_kobo > 0 AND fee_kobo >= 0", name="ck_paystack_withdrawal_amount"),
    )
    op.create_index("ix_paystack_beneficiaries_user_id", "paystack_beneficiaries", ["user_id"])
    op.create_index("ix_paystack_withdrawals_user_id", "paystack_withdrawals", ["user_id"])
    op.create_index("ix_paystack_withdrawals_checked_at", "paystack_withdrawals", ["checked_at"])


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            LOCK TABLE paystack_withdrawals, paystack_beneficiaries, transaction_pin_attempts
                IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM paystack_withdrawals) OR
               EXISTS (SELECT 1 FROM paystack_beneficiaries) OR
               EXISTS (SELECT 1 FROM transaction_pin_attempts) THEN
                RAISE EXCEPTION 'Cannot downgrade while withdrawal or PIN attempt records exist';
            END IF;
        END $$;
    """)
    op.drop_table("paystack_withdrawals")
    op.drop_table("paystack_beneficiaries")
    op.drop_table("transaction_pin_attempts")
