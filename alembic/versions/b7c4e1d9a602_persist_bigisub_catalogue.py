"""Persist synchronized BigiSub supplier catalogues without altering prices."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "b7c4e1d9a602"
down_revision = "f20a91c3d27b"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "bigisub_catalogue_products",
        sa.Column("product", sa.String(100), primary_key=True),
        sa.Column("service", sa.String(30), nullable=False),
        sa.Column("provider_product_id", sa.String(100), nullable=False),
        sa.Column("variant_key", sa.String(80), nullable=False, server_default="default"),
        sa.Column("utility", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.Column("provider_metadata", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("provider_cost_kobo", sa.BigInteger()),
        sa.Column("face_value_kobo", sa.BigInteger()),
        sa.Column("minimum_kobo", sa.BigInteger()),
        sa.Column("maximum_kobo", sa.BigInteger()),
        sa.Column("provider_available", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("provider_disabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("unavailable_reason", sa.String(300)),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("service", "provider_product_id", "variant_key", name="uq_big_catalogue_provider_variant"),
    )
    op.create_index("ix_big_catalogue_service_available", "bigisub_catalogue_products", ["service", "provider_available"])
    op.create_table(
        "bigisub_catalogue_syncs",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True)),
        sa.Column("retrieved_products", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_products", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("updated_products", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("unchanged_products", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("unavailable_products", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("awaiting_pricing", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("provider_status", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("provider_errors", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'{}'::jsonb")),
        sa.Column("supplier_cost_changes", postgresql.JSONB(astext_type=sa.Text()), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.create_index("ix_big_catalogue_sync_completed", "bigisub_catalogue_syncs", ["completed_at"])
    op.create_table(
        "bigisub_catalogue_alerts",
        sa.Column("id", sa.BigInteger(), primary_key=True, autoincrement=True),
        sa.Column("event_key", sa.String(200), nullable=False, unique=True),
        sa.Column("product", sa.String(100), sa.ForeignKey("bigisub_catalogue_products.product", ondelete="RESTRICT"), nullable=False),
        sa.Column("title", sa.String(120), nullable=False),
        sa.Column("message", sa.String(500), nullable=False),
        sa.Column("old_supplier_cost_kobo", sa.BigInteger()),
        sa.Column("new_supplier_cost_kobo", sa.BigInteger(), nullable=False),
        sa.Column("approved_selling_price_kobo", sa.BigInteger(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("read_at", sa.DateTime(timezone=True)),
    )
    op.create_index("ix_big_catalogue_alert_unread", "bigisub_catalogue_alerts", ["read_at", "created_at"])


def downgrade():
    op.drop_index("ix_big_catalogue_alert_unread", table_name="bigisub_catalogue_alerts")
    op.drop_table("bigisub_catalogue_alerts")
    op.drop_index("ix_big_catalogue_sync_completed", table_name="bigisub_catalogue_syncs")
    op.drop_table("bigisub_catalogue_syncs")
    op.drop_index("ix_big_catalogue_service_available", table_name="bigisub_catalogue_products")
    op.drop_table("bigisub_catalogue_products")
