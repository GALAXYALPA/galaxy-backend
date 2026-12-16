"""Session-bound transaction PIN recovery challenges."""
from alembic import op

revision = "e1284e66d172"
down_revision = "c72fb8a9e431"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE paystack_deposits ADD COLUMN provider_fee_kobo bigint
            CHECK (provider_fee_kobo BETWEEN 0 AND amount_kobo);
        CREATE TABLE topify_events (
            fingerprint varchar(64) PRIMARY KEY,
            reference varchar(120) NOT NULL,
            amount_kobo bigint NOT NULL,
            fee_kobo bigint NOT NULL,
            received_at timestamptz NOT NULL DEFAULT now(),
            CHECK (amount_kobo > fee_kobo AND fee_kobo >= 0)
        );
        CREATE INDEX topify_events_reference ON topify_events(reference);
        CREATE TABLE paystack_account_jobs (
            user_id uuid NOT NULL REFERENCES users(id),
            mode varchar(4) NOT NULL CHECK (mode IN ('test','live')),
            status varchar(20) NOT NULL DEFAULT 'queued',
            attempts integer NOT NULL DEFAULT 0,
            next_attempt timestamptz NOT NULL DEFAULT now(),
            claim uuid,
            PRIMARY KEY (user_id, mode)
        );
        CREATE INDEX paystack_account_jobs_due ON paystack_account_jobs(mode,next_attempt);
        CREATE TABLE device_refresh_sessions (
            session_id uuid PRIMARY KEY REFERENCES auth_sessions(id),
            digest varchar(64) NOT NULL UNIQUE,
            expires_at timestamptz NOT NULL
        );
        CREATE TABLE spent_device_refresh_tokens (
            digest varchar(64) PRIMARY KEY,
            session_id uuid NOT NULL REFERENCES device_refresh_sessions(session_id) ON DELETE CASCADE
        );
        CREATE TABLE transaction_pin_recovery (
            user_id uuid PRIMARY KEY REFERENCES users(id),
            session_id uuid NOT NULL REFERENCES auth_sessions(id),
            email text NOT NULL,
            digest text NOT NULL,
            issued_at timestamptz NOT NULL DEFAULT now(),
            expires_at timestamptz NOT NULL,
            attempts smallint NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 5)
        );
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM topify_events) THEN
                RAISE EXCEPTION 'Topify event records must be retained';
            END IF;
        END $$;
    """)
    op.drop_table("transaction_pin_recovery")
    op.drop_table("spent_device_refresh_tokens")
    op.drop_table("device_refresh_sessions")
    op.drop_table("paystack_account_jobs")
    op.drop_table("topify_events")
    op.drop_column("paystack_deposits", "provider_fee_kobo")
