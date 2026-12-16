"""Persist ChangeNOW creation idempotency and reconciliation metadata."""

import sqlalchemy as sa
from alembic import op


revision = "e4176c2b051a"
down_revision = "d94b08a346cf"
branch_labels = None
depends_on = None


FIELDS = (
    ("idempotency_key", sa.String(100)), ("request_fingerprint", sa.String(64)),
    ("intent_fingerprint", sa.String(64)), ("flow", sa.String(20)),
    ("destination_extra_id", sa.String(255)), ("refund_extra_id", sa.String(255)),
    ("payin_memo_required", sa.Boolean()), ("deposit_valid_until", sa.DateTime(timezone=True)), ("checked_at", sa.DateTime(timezone=True)),
    ("reconcile_requested_at", sa.DateTime(timezone=True)),
    ("callback_digest", sa.String(64)), ("provider_updated_at", sa.DateTime(timezone=True)),
    ("payin_hash", sa.String(255)), ("payout_hash", sa.String(255)), ("refund_hash", sa.String(255)),
)


def upgrade() -> None:
    for name, type_ in FIELDS:
        op.add_column("crypto_exchanges", sa.Column(name, type_, nullable=True))
    op.create_unique_constraint("uq_crypto_exchange_idempotency", "crypto_exchanges", ["user_id", "idempotency_key"])
    op.create_index("ix_crypto_exchange_intent", "crypto_exchanges", ["user_id", "intent_fingerprint"])
    op.create_index("ix_crypto_exchange_checked_at", "crypto_exchanges", ["checked_at"])


def downgrade() -> None:
    op.execute("""
        DO $$ BEGIN
            LOCK TABLE crypto_exchanges IN ACCESS EXCLUSIVE MODE;
            IF EXISTS (SELECT 1 FROM crypto_exchanges WHERE idempotency_key IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot downgrade while ChangeNOW intent records exist';
            END IF;
        END $$;
    """)
    op.drop_index("ix_crypto_exchange_checked_at", table_name="crypto_exchanges")
    op.drop_index("ix_crypto_exchange_intent", table_name="crypto_exchanges")
    op.drop_constraint("uq_crypto_exchange_idempotency", "crypto_exchanges", type_="unique")
    for name, _ in reversed(FIELDS):
        op.drop_column("crypto_exchanges", name)
