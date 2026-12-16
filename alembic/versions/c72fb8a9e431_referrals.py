"""Referral attribution, versioned campaigns and referral subledger."""
from alembic import op

revision = "c72fb8a9e431"
down_revision = "af186ab46020"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE referral_profiles (
            user_id uuid PRIMARY KEY REFERENCES users(id),
            code varchar(16) NOT NULL UNIQUE CHECK (code ~ '^ALPA[A-F0-9]{12}$'),
            enabled boolean NOT NULL DEFAULT true,
            parent_id uuid REFERENCES referral_profiles(user_id),
            created_at timestamptz NOT NULL DEFAULT now(),
            CHECK (parent_id IS DISTINCT FROM user_id)
        );
        DO $$ BEGIN
            LOOP
                INSERT INTO referral_profiles (user_id, code)
                SELECT u.id, 'ALPA' || upper(substr(replace(gen_random_uuid()::text, '-', ''), 1, 12))
                FROM users u WHERE NOT EXISTS (SELECT 1 FROM referral_profiles p WHERE p.user_id=u.id)
                ON CONFLICT DO NOTHING;
                EXIT WHEN NOT EXISTS (SELECT 1 FROM users u
                    WHERE NOT EXISTS (SELECT 1 FROM referral_profiles p WHERE p.user_id=u.id));
            END LOOP;
        END $$;
        CREATE INDEX referral_profiles_parent ON referral_profiles(parent_id, created_at);
        CREATE FUNCTION require_existing_referrer() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.parent_id IS NOT NULL AND NOT EXISTS
                (SELECT 1 FROM referral_profiles WHERE user_id=NEW.parent_id) THEN
                RAISE EXCEPTION 'Referrer must exist before attribution';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER require_existing_referrer BEFORE INSERT ON referral_profiles
        FOR EACH ROW EXECUTE FUNCTION require_existing_referrer();
        CREATE FUNCTION preserve_referral_attribution() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            IF TG_OP = 'DELETE' OR NEW.parent_id IS DISTINCT FROM OLD.parent_id
                OR NEW.user_id IS DISTINCT FROM OLD.user_id OR NEW.code IS DISTINCT FROM OLD.code THEN
                RAISE EXCEPTION 'Referral attribution is immutable';
            END IF;
            RETURN NEW;
        END $$;
        CREATE TRIGGER preserve_referral_attribution BEFORE UPDATE OR DELETE ON referral_profiles
        FOR EACH ROW EXECUTE FUNCTION preserve_referral_attribution();
        CREATE TABLE referral_rules (
            version bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            terms jsonb NOT NULL,
            created_at timestamptz NOT NULL DEFAULT now()
        );
        INSERT INTO referral_rules(terms) VALUES (
            '{"enabled": false,"first_kobo": 10000,"minimum_kobo": 100000,"budget_kobo": 0,
              "minimum_transfer_kobo": 100000,"profit_bps": 3000,"hold_hours": 24,"stack": false,
              "services": {"airtime": {"bps": 20},"data": {"bps": 50},"cable": {"bps": 20},
              "electricity": {"bps": 10},"smile": {"bps": 30}}}'::jsonb);
        CREATE TABLE referral_events (
            purchase_id uuid PRIMARY KEY REFERENCES utility_intents(id),
            rule_version bigint NOT NULL REFERENCES referral_rules(version),
            created_at timestamptz NOT NULL DEFAULT now(),
            processed boolean NOT NULL DEFAULT false
        );
        CREATE TABLE referral_rewards (
            purchase_id uuid PRIMARY KEY REFERENCES referral_events(purchase_id),
            referrer uuid NOT NULL REFERENCES users(id),
            referred uuid NOT NULL REFERENCES users(id),
            service text NOT NULL,
            gross_kobo bigint NOT NULL,
            cost_kobo bigint NOT NULL,
            profit_kobo bigint NOT NULL,
            first_kobo bigint NOT NULL CHECK (first_kobo >= 0),
            recurring_kobo bigint NOT NULL CHECK (recurring_kobo >= 0),
            rule_version bigint NOT NULL REFERENCES referral_rules(version),
            created_at timestamptz NOT NULL,
            available_at timestamptz NOT NULL,
            payable_journal varchar(120) REFERENCES finance_journals(reference),
            reversal_journal varchar(120) REFERENCES finance_journals(reference),
            reversed_at timestamptz,
            reclaimed_kobo bigint NOT NULL DEFAULT 0 CHECK (reclaimed_kobo >= 0),
            CHECK (first_kobo + recurring_kobo > 0)
        );
        CREATE UNIQUE INDEX referral_first_reward ON referral_rewards(referred) WHERE first_kobo > 0;
        CREATE INDEX referral_rewards_owner ON referral_rewards(referrer, created_at DESC);
        CREATE TABLE referral_transfers (
            user_id uuid NOT NULL REFERENCES users(id),
            key varchar(100) NOT NULL,
            amount_kobo bigint NOT NULL CHECK (amount_kobo > 0),
            reference varchar(120) NOT NULL UNIQUE REFERENCES finance_journals(reference),
            wallet_transaction uuid NOT NULL UNIQUE REFERENCES transactions(id),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (user_id, key)
        );
        CREATE TABLE referral_recovery (
            purchase_id uuid PRIMARY KEY REFERENCES referral_rewards(purchase_id),
            user_id uuid NOT NULL REFERENCES users(id),
            amount_kobo bigint NOT NULL CHECK (amount_kobo > 0),
            created_at timestamptz NOT NULL DEFAULT now()
        );
        INSERT INTO finance_accounts(code) VALUES
            ('referral_payable'), ('referral_reserve');
    """)


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM referral_profiles WHERE parent_id IS NOT NULL)
                OR EXISTS (SELECT 1 FROM referral_events)
                OR EXISTS (SELECT 1 FROM referral_rules WHERE version > 1) THEN
                RAISE EXCEPTION 'Referral attribution and financial history must be retained';
            END IF;
        END $$;
        DROP TABLE referral_recovery, referral_transfers, referral_rewards, referral_events,
            referral_rules, referral_profiles;
        DROP FUNCTION preserve_referral_attribution();
        DROP FUNCTION require_existing_referrer();
        DELETE FROM finance_accounts WHERE code IN ('referral_payable','referral_reserve');
    """)
