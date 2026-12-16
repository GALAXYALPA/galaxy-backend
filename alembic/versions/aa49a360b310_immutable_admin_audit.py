"""Protect administrative audit records from mutation."""

from alembic import op

revision = "aa49a360b310"
down_revision = "ab4e1ac39802"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TRIGGER admin_audit_no_mutation
        BEFORE UPDATE OR DELETE OR TRUNCATE ON admin_audit_logs
        FOR EACH STATEMENT EXECUTE FUNCTION finance_immutable()
    """)


def downgrade():
    op.execute("DROP TRIGGER admin_audit_no_mutation ON admin_audit_logs")
