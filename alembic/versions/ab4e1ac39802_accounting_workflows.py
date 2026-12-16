"""Store append-only accounting evidence, proposals, and decisions."""
import sqlalchemy as sa
from alembic import op

revision = "ab4e1ac39802"
down_revision = "96b749d853de"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("INSERT INTO finance_accounts(code) VALUES ('company_pending_settlement')")
    for name in ("accounting_evidence", "accounting_cases", "accounting_evidence_reviews", "accounting_decisions"):
        review = name.endswith(("reviews", "decisions"))
        parent = "accounting_evidence" if name.endswith("reviews") else "accounting_cases"
        op.create_table(
            name,
            sa.Column("id", sa.Uuid(), sa.ForeignKey(f"{parent}.id") if review else None, primary_key=True),
            sa.Column("actor", sa.Uuid(), sa.ForeignKey("admins.id"), nullable=False),
            sa.Column("data", sa.JSON(), nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        )
        op.execute(f"""CREATE TRIGGER {name}_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON {name}
                    FOR EACH STATEMENT EXECUTE FUNCTION finance_immutable()""")


def downgrade():
    names = ("accounting_decisions", "accounting_evidence_reviews", "accounting_cases", "accounting_evidence")
    op.execute("LOCK TABLE " + ", ".join(names) + " IN ACCESS EXCLUSIVE MODE")
    for name in names:
        op.execute(f"""DO $$ BEGIN IF EXISTS (SELECT 1 FROM {name}) THEN
                   RAISE EXCEPTION 'Accounting evidence and decision history must be retained';
                   END IF; END $$""")
    for name in names:
        op.drop_table(name)
    op.execute("DELETE FROM finance_accounts WHERE code = 'company_pending_settlement'")
