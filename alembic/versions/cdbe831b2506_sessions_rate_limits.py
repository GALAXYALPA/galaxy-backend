"""Persist revocable authentication sessions and distributed request counters."""
from alembic import op

revision = "cdbe831b2506"
down_revision = "b6c2a703da15"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
    CREATE TABLE auth_sessions (
        id uuid PRIMARY KEY, subject uuid NOT NULL, realm text NOT NULL CHECK (realm IN ('customer','admin')),
        created_at timestamptz NOT NULL DEFAULT now(), expires_at timestamptz NOT NULL, revoked_at timestamptz
    );
    CREATE INDEX auth_sessions_owner ON auth_sessions (realm,subject,created_at DESC);
    CREATE TABLE email_change_challenges (
        subject uuid PRIMARY KEY REFERENCES users(id), email text NOT NULL,
        digest varchar(64) UNIQUE NOT NULL, expires_at timestamptz NOT NULL
    );
    CREATE TABLE api_rate_windows (
        scope text NOT NULL, actor text NOT NULL, window_start bigint NOT NULL,
        attempts integer NOT NULL, PRIMARY KEY (scope,actor,window_start)
    );
    CREATE INDEX api_rate_cleanup ON api_rate_windows (window_start);
    CREATE FUNCTION auth_revoke_changed_account() RETURNS trigger LANGUAGE plpgsql AS $$
    DECLARE realm_name text;
    BEGIN
        realm_name := CASE WHEN TG_TABLE_NAME = 'users' THEN 'customer' ELSE 'admin' END;
        IF (to_jsonb(OLD)->'password_hash', to_jsonb(OLD)->'is_active', to_jsonb(OLD)->'role',
            to_jsonb(OLD)->'email', to_jsonb(OLD)->'phone') IS DISTINCT FROM
           (to_jsonb(NEW)->'password_hash', to_jsonb(NEW)->'is_active', to_jsonb(NEW)->'role',
            to_jsonb(NEW)->'email', to_jsonb(NEW)->'phone') THEN
            IF realm_name = 'customer' THEN
                DELETE FROM email_change_challenges WHERE subject=OLD.id;
            END IF;
            UPDATE auth_sessions SET revoked_at=now()
            WHERE subject=OLD.id AND realm=realm_name AND revoked_at IS NULL;
        END IF;
        RETURN NEW;
    END $$;
    CREATE TRIGGER revoke_changed_customer AFTER UPDATE ON users
        FOR EACH ROW EXECUTE FUNCTION auth_revoke_changed_account();
    CREATE TRIGGER revoke_changed_admin AFTER UPDATE ON admins
        FOR EACH ROW EXECUTE FUNCTION auth_revoke_changed_account();
    """)


def downgrade():
    op.execute("DROP TRIGGER revoke_changed_customer ON users")
    op.execute("DROP TRIGGER revoke_changed_admin ON admins")
    op.execute("DROP FUNCTION auth_revoke_changed_account()")
    op.drop_table("email_change_challenges")
    op.drop_table("api_rate_windows")
    op.drop_table("auth_sessions")
