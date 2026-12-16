from alembic import op
import sqlalchemy as sa

revision = "af186ab46020"
down_revision = "cdbe831b2506"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("users", sa.Column("email_verified_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("paystack_beneficiaries", sa.Column("ngn_approval_id", sa.Uuid(),
        sa.ForeignKey("admin_audit_logs.id"), nullable=True))


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM paystack_beneficiaries WHERE ngn_approval_id IS NOT NULL)
                OR EXISTS (SELECT 1 FROM users WHERE email_verified_at IS NOT NULL) THEN
                RAISE EXCEPTION 'Cannot downgrade while independent verification evidence is in use';
            END IF;
        END $$;
    """)
    op.drop_column("paystack_beneficiaries", "ngn_approval_id")
    op.drop_column("users", "email_verified_at")
