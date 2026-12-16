"""Create durable Utility purchase intents."""

from alembic import op
import sqlalchemy as sa

revision = "96b749d853de"
down_revision = "31dd6c020f4b"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("INSERT INTO finance_accounts (code) VALUES ('utility_payable'), ('provider_reserved')")
    op.create_table(
        "utility_intents",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("product", sa.String(100), nullable=False),
        sa.Column("price_version", sa.Integer(), nullable=False),
        sa.Column("recipient", sa.String(64), nullable=False),
        sa.Column("face_kobo", sa.BigInteger(), nullable=False),
        sa.Column("cost_kobo", sa.BigInteger(), nullable=False),
        sa.Column("selling_kobo", sa.BigInteger(), nullable=False),
        sa.Column("fee_kobo", sa.BigInteger(), nullable=False),
        sa.Column("state", sa.String(20), nullable=False),
        sa.Column("provider_id", sa.String(120), unique=True),
        sa.Column("wallet_transaction", sa.Uuid(), sa.ForeignKey("transactions.id"), unique=True),
        sa.Column("refund_transaction", sa.Uuid(), sa.ForeignKey("transactions.id"), unique=True),
        sa.Column("fulfillment", sa.JSON()),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["product", "price_version"], ["product_price_versions.product",
                                                             "product_price_versions.version"]),
        sa.CheckConstraint("cost_kobo > 0 AND selling_kobo > 0 AND fee_kobo >= 0 AND face_kobo > 0"),
    )
    op.create_index("ix_utility_history", "utility_intents", ["user_id", "created_at"])
    op.create_index(
        "ix_utility_open_recipient", "utility_intents", ["user_id", "product", "recipient"],
        unique=True, postgresql_where=sa.text("state IN ('dispatching', 'pending', 'uncertain')"),
    )
    op.execute("""
        CREATE FUNCTION utility_guard_intent() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF ROW(OLD.id, OLD.user_id, OLD.product, OLD.price_version, OLD.recipient,
                   OLD.face_kobo, OLD.cost_kobo, OLD.selling_kobo, OLD.fee_kobo, OLD.created_at, OLD.expires_at)
               IS DISTINCT FROM ROW(NEW.id, NEW.user_id, NEW.product, NEW.price_version, NEW.recipient,
                   NEW.face_kobo, NEW.cost_kobo, NEW.selling_kobo, NEW.fee_kobo, NEW.created_at, NEW.expires_at)
               OR (OLD.wallet_transaction IS NOT NULL AND OLD.wallet_transaction IS DISTINCT FROM NEW.wallet_transaction)
               OR (OLD.provider_id IS NOT NULL AND OLD.provider_id IS DISTINCT FROM NEW.provider_id)
               OR OLD.state IN ('fulfilled', 'refunded') THEN
                RAISE EXCEPTION 'Utility financial terms and terminal records are immutable';
            END IF;
            RETURN NEW;
        END; $$;
        CREATE TRIGGER utility_guard_intent BEFORE UPDATE ON utility_intents
        FOR EACH ROW EXECUTE FUNCTION utility_guard_intent();
        CREATE TRIGGER utility_no_delete BEFORE DELETE OR TRUNCATE ON utility_intents
        FOR EACH STATEMENT EXECUTE FUNCTION finance_immutable();
    """)


def downgrade():
    op.execute("""
        LOCK TABLE utility_intents IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM utility_intents) THEN
                RAISE EXCEPTION 'Cannot downgrade recorded utility intents';
            END IF;
        END $$;
    """)
    op.drop_table("utility_intents")
    op.execute("DROP FUNCTION utility_guard_intent()")
    op.execute("DELETE FROM finance_accounts WHERE code IN ('utility_payable', 'provider_reserved')")
