from alembic import op
import sqlalchemy as sa

revision = "6fdb2b7abf10"
down_revision = "b63a90fbd982"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "product_price_versions",
        sa.Column("product", sa.String(100), primary_key=True),
        sa.Column("version", sa.Integer(), primary_key=True),
        sa.Column("terms", sa.JSON(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False,
                  server_default=sa.func.now()),
    )
    op.execute("""
        CREATE FUNCTION reject_product_price_changes() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'Product price versions are append-only';
        END;
        $$;
    """)
    op.execute("""
        CREATE TRIGGER product_price_versions_immutable
        BEFORE UPDATE OR DELETE OR TRUNCATE ON product_price_versions
        FOR EACH STATEMENT EXECUTE FUNCTION reject_product_price_changes();
    """)


def downgrade() -> None:
    op.execute("LOCK TABLE product_price_versions IN ACCESS EXCLUSIVE MODE")
    op.execute("""
        DO $$
        BEGIN
            IF EXISTS (SELECT 1 FROM product_price_versions) THEN
                RAISE EXCEPTION 'Cannot downgrade with recorded product prices';
            END IF;
        END;
        $$;
    """)
    op.drop_table("product_price_versions")
    op.execute("DROP FUNCTION reject_product_price_changes()")
