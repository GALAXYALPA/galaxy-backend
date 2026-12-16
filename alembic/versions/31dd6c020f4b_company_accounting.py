"""Create the NGN general ledger and treasury approval records."""

from alembic import op
import sqlalchemy as sa

revision = "31dd6c020f4b"
down_revision = "6fdb2b7abf10"
branch_labels = None
depends_on = None

ACCOUNTS = (
    "customer_liability", "treasury", "treasury_reserved", "service_revenue", "provider_cost",
    "provider_prepaid", "company_expense", "pending_settlement",
    "restricted_funds", "refund_liability", "opening_equity",
)


def upgrade():
    op.create_table("finance_accounts", sa.Column("code", sa.String(40), primary_key=True))
    op.bulk_insert(sa.table("finance_accounts", sa.column("code")), [{"code": code} for code in ACCOUNTS])
    op.create_table(
        "finance_journals",
        sa.Column("reference", sa.String(120), primary_key=True),
        sa.Column("kind", sa.String(40), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("category", sa.String(40)),
        sa.Column("reverses", sa.String(120), sa.ForeignKey("finance_journals.reference"), unique=True),
        sa.CheckConstraint("reverses IS NULL OR reverses <> reference", name="finance_no_self_reversal"),
        sa.Column("posting_xid", sa.BigInteger(), nullable=False, server_default=sa.text("txid_current()")),
        sa.Column("posted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_finance_journals_posted_at", "finance_journals", ["posted_at", "reference"])
    op.create_table(
        "finance_entries",
        sa.Column("journal", sa.String(120), sa.ForeignKey(
            "finance_journals.reference", deferrable=True, initially="DEFERRED"), primary_key=True),
        sa.Column("account", sa.String(40), sa.ForeignKey("finance_accounts.code"), primary_key=True),
        sa.Column("signed_kobo", sa.BigInteger(), nullable=False),
        sa.CheckConstraint("signed_kobo <> 0", name="finance_nonzero_entry"),
    )
    op.create_index("ix_finance_entries_account", "finance_entries", ["account"])
    op.create_table(
        "finance_requests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("kind", sa.String(30), nullable=False),
        sa.Column("amount_kobo", sa.BigInteger(), nullable=False),
        sa.Column("description", sa.Text(), nullable=False),
        sa.Column("category", sa.String(40)),
        sa.Column("evidence", sa.String(150)),
        sa.Column("state", sa.String(30), nullable=False),
        sa.Column("requester", sa.Uuid(), sa.ForeignKey("admins.id"), nullable=False),
        sa.Column("reviewer", sa.Uuid(), sa.ForeignKey("admins.id")),
        sa.Column("decision_reason", sa.Text()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("reviewed_at", sa.DateTime(timezone=True)),
        sa.CheckConstraint("amount_kobo >= 0 AND amount_kobo <= 1000000000000000", name="finance_request_amount"),
        sa.CheckConstraint("reviewer IS NULL OR reviewer <> requester", name="finance_distinct_reviewer"),
    )
    op.create_index(
        "ix_finance_invoice_once", "finance_requests", ["evidence"], unique=True,
        postgresql_where=sa.text("kind = 'expense' AND state <> 'rejected'"),
    )
    op.create_index("ix_finance_requests_created_at", "finance_requests", ["created_at", "id"])
    op.execute("""
        CREATE FUNCTION finance_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN RAISE EXCEPTION 'Posted financial records are immutable'; END; $$;
        CREATE TRIGGER finance_journals_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON finance_journals
        FOR EACH STATEMENT EXECUTE FUNCTION finance_immutable();
        CREATE TRIGGER finance_entries_immutable BEFORE UPDATE OR DELETE OR TRUNCATE ON finance_entries
        FOR EACH STATEMENT EXECUTE FUNCTION finance_immutable();
        CREATE TRIGGER finance_requests_no_delete BEFORE DELETE OR TRUNCATE ON finance_requests
        FOR EACH STATEMENT EXECUTE FUNCTION finance_immutable();
        CREATE FUNCTION finance_guard_request() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF ROW(OLD.id, OLD.kind, OLD.amount_kobo, OLD.description, OLD.category,
                   OLD.evidence, OLD.requester, OLD.created_at)
                IS DISTINCT FROM ROW(NEW.id, NEW.kind, NEW.amount_kobo, NEW.description, NEW.category,
                   NEW.evidence, NEW.requester, NEW.created_at)
                OR NOT (
                    (OLD.state = 'pending' AND NEW.state IN ('rejected', 'posted', 'approved_held')
                     AND NEW.reviewer IS NOT NULL AND NEW.reviewed_at IS NOT NULL AND NEW.decision_reason IS NOT NULL)
                    OR (OLD.state = 'approved_held' AND NEW.state = 'released'
                        AND ROW(OLD.reviewer, OLD.reviewed_at, OLD.decision_reason)
                            IS NOT DISTINCT FROM ROW(NEW.reviewer, NEW.reviewed_at, NEW.decision_reason))
                )
            THEN
                RAISE EXCEPTION 'Invalid finance request transition';
            END IF;
            RETURN NEW;
        END; $$;
        CREATE TRIGGER finance_guard_request BEFORE UPDATE ON finance_requests
        FOR EACH ROW EXECUTE FUNCTION finance_guard_request();
        CREATE FUNCTION finance_reject_late_entry() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF EXISTS (SELECT 1 FROM finance_journals WHERE reference = NEW.journal) THEN
                RAISE EXCEPTION 'Posted financial records are immutable';
            END IF;
            RETURN NEW;
        END; $$;
        CREATE TRIGGER finance_reject_late_entry BEFORE INSERT ON finance_entries
        FOR EACH ROW EXECUTE FUNCTION finance_reject_late_entry();
        CREATE FUNCTION finance_stamp_journal() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN NEW.posting_xid := txid_current(); RETURN NEW; END; $$;
        CREATE TRIGGER finance_stamp_journal BEFORE INSERT ON finance_journals
        FOR EACH ROW EXECUTE FUNCTION finance_stamp_journal();
        CREATE FUNCTION finance_check_entry_owner() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM finance_journals
                           WHERE reference = NEW.journal AND posting_xid = txid_current()) THEN
                RAISE EXCEPTION 'Journal and entries must be posted in the same transaction';
            END IF;
            RETURN NULL;
        END; $$;
        CREATE CONSTRAINT TRIGGER finance_check_entry_owner AFTER INSERT ON finance_entries
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION finance_check_entry_owner();
        CREATE FUNCTION finance_check_balance() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE entry_count bigint; total numeric;
        BEGIN
            SELECT count(*), coalesce(sum(signed_kobo), 0) INTO entry_count, total
            FROM finance_entries WHERE journal = NEW.reference;
            IF entry_count < 2 OR total <> 0 THEN
                RAISE EXCEPTION 'Financial journal must balance';
            END IF;
            IF NEW.reverses IS NOT NULL AND EXISTS (
                SELECT account FROM finance_entries
                WHERE journal IN (NEW.reference, NEW.reverses)
                GROUP BY account HAVING count(*) <> 2 OR sum(signed_kobo) <> 0
            ) THEN
                RAISE EXCEPTION 'A reversal must offset every original entry';
            END IF;
            RETURN NULL;
        END; $$;
        CREATE CONSTRAINT TRIGGER finance_check_balance AFTER INSERT ON finance_journals
        DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION finance_check_balance();
    """)


def downgrade():
    op.execute("""
        LOCK TABLE finance_journals, finance_requests IN ACCESS EXCLUSIVE MODE;
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM finance_journals) OR EXISTS (SELECT 1 FROM finance_requests) THEN
                RAISE EXCEPTION 'Cannot downgrade recorded company finances';
            END IF;
        END $$;
    """)
    for table in ("finance_requests", "finance_entries", "finance_journals", "finance_accounts"):
        op.drop_table(table)
    for function in ("finance_check_entry_owner", "finance_stamp_journal", "finance_guard_request", "finance_check_balance", "finance_reject_late_entry", "finance_immutable"):
        op.execute(f"DROP FUNCTION {function}()")
