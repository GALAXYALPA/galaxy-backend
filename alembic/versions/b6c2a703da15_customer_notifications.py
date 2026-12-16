"""Persist customer notifications from committed domain transitions."""
from alembic import op

revision = "b6c2a703da15"
down_revision = "aa49a360b310"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        CREATE TABLE customer_notifications (
            id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            user_id uuid NOT NULL REFERENCES users(id),
            event_key varchar(200) NOT NULL,
            category varchar(24) NOT NULL,
            title varchar(120) NOT NULL,
            message varchar(1200) NOT NULL,
            target_kind varchar(20),
            target_id uuid,
            created_at timestamptz NOT NULL DEFAULT now(),
            read_at timestamptz,
            expires_at timestamptz,
            UNIQUE (user_id, event_key)
        );
        CREATE INDEX notification_history ON customer_notifications (user_id, id DESC);
        CREATE INDEX notification_unread ON customer_notifications (user_id) WHERE read_at IS NULL;
        CREATE TABLE announcement_preferences (
            user_id uuid PRIMARY KEY REFERENCES users(id),
            enabled boolean NOT NULL
        );
        CREATE TABLE customer_announcements (
            id uuid PRIMARY KEY,
            title varchar(120) NOT NULL,
            message varchar(1200) NOT NULL,
            audience varchar(16) NOT NULL CHECK (audience IN ('all', 'verified')),
            created_by uuid NOT NULL REFERENCES admins(id),
            created_at timestamptz NOT NULL DEFAULT now(),
            published_at timestamptz,
            expires_at timestamptz
        );
        CREATE FUNCTION customer_notify() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            owner uuid; target uuid; category text; state text; evt text; heading text;
            n jsonb := to_jsonb(NEW); prior jsonb;
        BEGIN
            IF TG_OP = 'UPDATE' THEN prior := to_jsonb(OLD); END IF;
            IF TG_TABLE_NAME = 'users' THEN
                owner := NEW.id;
                IF TG_OP = 'INSERT' THEN
                    category := 'account'; state := 'registered'; heading := 'Welcome to ALPA GALAXY';
                ELSIF (n->'is_active') IS DISTINCT FROM (prior->'is_active') THEN
                    category := 'security'; state := CASE WHEN NEW.is_active THEN 'reactivated' ELSE 'restricted' END;
                    heading := CASE WHEN NEW.is_active THEN 'Account access restored' ELSE 'Account access restricted' END;
                ELSIF (n->'transaction_pin_hash') IS DISTINCT FROM (prior->'transaction_pin_hash')
                   OR (n->'password_hash') IS DISTINCT FROM (prior->'password_hash') THEN
                    category := 'security'; state := 'settings_updated'; heading := 'Security settings updated';
                ELSE RETURN NEW; END IF;
                evt := 'account:' || state || ':' || txid_current();
            ELSIF TG_TABLE_NAME = 'transactions' THEN
                state := NEW.status;
                IF TG_OP = 'UPDATE' AND n->'status' = prior->'status' THEN RETURN NEW; END IF;
                SELECT user_id INTO owner FROM wallets WHERE id = NEW.wallet_id;
                target := NEW.id;
                IF state <> 'completed' THEN RETURN NEW; END IF;
                IF NEW.transaction_type LIKE '%refund%' OR NEW.transaction_type LIKE '%reversal%' THEN
                    category := 'refund'; heading := 'Wallet refund or reversal recorded';
                ELSIF NEW.transaction_type = 'deposit' THEN
                    category := 'wallet'; heading := 'Wallet funding completed';
                ELSE RETURN NEW; END IF;
                evt := 'wallet:' || target || ':' || state;
            ELSE
                owner := NEW.user_id;
                state := n->>'status';
                IF TG_TABLE_NAME = 'kyc_attempts' THEN
                    IF NEW.environment <> 'live' THEN RETURN NEW; END IF;
                    category := 'verification'; heading := 'Identity verification updated';
                    IF state NOT IN ('pending', 'approved', 'rejected', 'expired', 'revoked') THEN RETURN NEW; END IF;
                ELSIF TG_TABLE_NAME = 'utility_intents' THEN
                    category := 'utility'; heading := 'Utility purchase updated'; target := NEW.id;
                    state := NEW.state;
                    IF state NOT IN ('dispatching','pending','uncertain','fulfilled','refunded') THEN RETURN NEW; END IF;
                ELSIF TG_TABLE_NAME = 'crypto_exchanges' THEN
                    category := 'exchange'; heading := 'Cryptocurrency exchange updated'; target := NEW.id;
                    IF state NOT IN ('creation_unknown','creation_blocked','new','waiting','confirming','exchanging',
                                     'sending','finished','failed','refunded','expired','hold','verifying') THEN RETURN NEW; END IF;
                ELSE
                    category := 'withdrawal'; heading := 'Withdrawal updated';
                    target := (n->>'transaction_id')::uuid;
                    IF state NOT IN ('queued','approval_required','reserved','submitting','pending','unknown','success','successful','completed',
                                     'failed','reversed','refunded','review') THEN RETURN NEW; END IF;
                END IF;
                IF TG_OP = 'UPDATE' AND state = COALESCE(prior->>'state', prior->>'status') THEN RETURN NEW; END IF;
                evt := category || ':' || COALESCE(n->>'id', n->>'reference') || ':' || state;
            END IF;
            INSERT INTO customer_notifications (user_id,event_key,category,title,message,target_kind,target_id)
            VALUES (owner,evt,category,heading,
                    CASE WHEN category IN ('account','security') THEN heading ELSE replace(state,'_',' ') END,
                    CASE WHEN target IS NOT NULL THEN category ELSE NULL END,target)
            ON CONFLICT (user_id,event_key) DO NOTHING;
            RETURN NEW;
        END $$;
    """)
    for table in ("users", "transactions", "kyc_attempts", "utility_intents", "crypto_exchanges", "paystack_withdrawals"):
        op.execute(f"CREATE TRIGGER notify_customer AFTER INSERT OR UPDATE ON {table} FOR EACH ROW EXECUTE FUNCTION customer_notify()")


def downgrade():
    op.execute("""
        DO $$ BEGIN
            IF EXISTS (SELECT 1 FROM customer_announcements)
               OR EXISTS (SELECT 1 FROM customer_notifications WHERE read_at IS NOT NULL)
               OR EXISTS (SELECT 1 FROM announcement_preferences) THEN
                RAISE EXCEPTION 'Customer notification history must be retained';
            END IF;
        END $$;
    """)
    for table in ("users", "transactions", "kyc_attempts", "utility_intents", "crypto_exchanges", "paystack_withdrawals"):
        op.execute(f"DROP TRIGGER notify_customer ON {table}")
    op.execute("DROP FUNCTION customer_notify()")
    op.drop_table("announcement_preferences")
    op.drop_table("customer_announcements")
    op.drop_table("customer_notifications")
