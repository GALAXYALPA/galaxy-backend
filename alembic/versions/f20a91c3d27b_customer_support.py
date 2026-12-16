"""Persistent customer support conversations and live chat."""
from alembic import op

revision = "f20a91c3d27b"
down_revision = "e1284e66d172"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
    CREATE TABLE support_categories (
      id varchar(60) PRIMARY KEY, name varchar(80) NOT NULL, description varchar(300),
      enabled boolean NOT NULL DEFAULT true, sort_order integer NOT NULL DEFAULT 0,
      created_at timestamptz NOT NULL DEFAULT now()
    );
    INSERT INTO support_categories(id,name,sort_order) VALUES
      ('wallet_deposits','Wallet deposits',1),('bank_withdrawals','Bank withdrawals',2),
      ('failed_transactions','Failed transactions',3),('airtime_purchases','Airtime purchases',4),
      ('mobile_data','Mobile data purchases',5),('electricity','Electricity payments',6),
      ('cable','Cable subscriptions',7),('cryptocurrency','Cryptocurrency transactions',8),
      ('verification','Account verification',9),('referrals','Referral earnings',10),
      ('transaction_pin','Transaction PIN',11),('account_security','Account security',12),
      ('login_registration','Login and registration',13),('general','General enquiries',14);

    CREATE TABLE support_conversations (
      id uuid PRIMARY KEY, reference varchar(32) NOT NULL UNIQUE,
      customer_id uuid NOT NULL REFERENCES users(id), assigned_agent_id uuid REFERENCES admins(id),
      category varchar(60) NOT NULL REFERENCES support_categories(id), subject varchar(160) NOT NULL,
      status varchar(32) NOT NULL CHECK(status IN ('waiting','assigned','active','pending_customer_response','resolved','closed')),
      priority varchar(16) NOT NULL DEFAULT 'normal' CHECK(priority IN ('low','normal','high','urgent')),
      transaction_reference varchar(120), created_at timestamptz NOT NULL DEFAULT now(),
      last_message_at timestamptz NOT NULL DEFAULT now(), first_response_at timestamptz,
      resolved_at timestamptz, closed_at timestamptz
    );
    CREATE INDEX support_conversations_queue ON support_conversations(status,last_message_at DESC);
    CREATE INDEX support_conversations_customer ON support_conversations(customer_id,last_message_at DESC);
    CREATE INDEX support_conversations_agent ON support_conversations(assigned_agent_id,status,last_message_at DESC);

    CREATE TABLE support_messages (
      id uuid PRIMARY KEY, conversation_id uuid NOT NULL REFERENCES support_conversations(id),
      sender_id uuid, sender_type varchar(16) NOT NULL CHECK(sender_type IN ('customer','agent','system')),
      message_type varchar(20) NOT NULL DEFAULT 'text' CHECK(message_type IN ('text','image','file','system')),
      content text NOT NULL CHECK(length(content) BETWEEN 1 AND 4000),
      client_message_id varchar(100) NOT NULL, created_at timestamptz NOT NULL DEFAULT now(),
      UNIQUE(conversation_id,sender_type,client_message_id)
    );
    CREATE INDEX support_messages_history ON support_messages(conversation_id,created_at DESC);

    CREATE TABLE support_idempotency (
      customer_id uuid NOT NULL REFERENCES users(id), idempotency_key varchar(100) NOT NULL,
      conversation_id uuid NOT NULL REFERENCES support_conversations(id), created_at timestamptz NOT NULL DEFAULT now(),
      PRIMARY KEY(customer_id,idempotency_key)
    );
    CREATE TABLE support_assignments (
      id bigserial PRIMARY KEY, conversation_id uuid NOT NULL REFERENCES support_conversations(id),
      agent_id uuid NOT NULL REFERENCES admins(id), assigned_by uuid NOT NULL REFERENCES admins(id),
      action varchar(20) NOT NULL CHECK(action IN ('accepted','assigned','transferred')),
      created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE support_read_receipts (
      conversation_id uuid NOT NULL REFERENCES support_conversations(id), reader_type varchar(16) NOT NULL,
      reader_id uuid NOT NULL, last_read_at timestamptz NOT NULL DEFAULT now(),
      PRIMARY KEY(conversation_id,reader_type,reader_id)
    );
    CREATE TABLE support_internal_notes (
      id bigserial PRIMARY KEY, conversation_id uuid NOT NULL REFERENCES support_conversations(id),
      admin_id uuid NOT NULL REFERENCES admins(id), content text NOT NULL CHECK(length(content) BETWEEN 1 AND 4000),
      created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE support_ratings (
      conversation_id uuid PRIMARY KEY REFERENCES support_conversations(id), customer_id uuid NOT NULL REFERENCES users(id),
      score smallint NOT NULL CHECK(score BETWEEN 1 AND 5), comment text,
      created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE support_attachments (
      id uuid PRIMARY KEY, conversation_id uuid NOT NULL REFERENCES support_conversations(id),
      message_id uuid REFERENCES support_messages(id), uploaded_by uuid NOT NULL,
      original_name varchar(255) NOT NULL, storage_key varchar(100) NOT NULL UNIQUE,
      content_type varchar(80) NOT NULL CHECK(content_type IN ('image/jpeg','image/png','image/webp','application/pdf')),
      size_bytes integer NOT NULL CHECK(size_bytes BETWEEN 1 AND 10485760), sha256 varchar(64) NOT NULL,
      created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE support_agent_availability (
      admin_id uuid PRIMARY KEY REFERENCES admins(id), available boolean NOT NULL DEFAULT false,
      updated_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE support_ws_tickets (
      token_hash varchar(64) PRIMARY KEY, owner_id uuid NOT NULL, realm varchar(12) NOT NULL CHECK(realm IN ('customer','admin')),
      conversation_id uuid REFERENCES support_conversations(id), expires_at timestamptz NOT NULL,
      used_at timestamptz, created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE INDEX support_ws_ticket_expiry ON support_ws_tickets(expires_at);
    CREATE TABLE support_settings (
      id smallint PRIMARY KEY CHECK(id=1), email varchar(255), email_enabled boolean NOT NULL DEFAULT false,
      email_instructions varchar(1000), phone varchar(30), phone_enabled boolean NOT NULL DEFAULT false,
      phone_instructions varchar(1000), live_chat_enabled boolean NOT NULL DEFAULT true,
      expected_response_minutes integer NOT NULL DEFAULT 60,
      time_zone varchar(60) NOT NULL DEFAULT 'Africa/Lagos',
      offline_message text NOT NULL DEFAULT 'Our support representatives are currently unavailable. Your message has been received and will remain in our support queue until an agent responds.',
      welcome_message text NOT NULL DEFAULT 'Welcome to ALPA GALAXY Support. Your conversation has been forwarded to our customer support team. A support representative will respond as soon as possible.',
      security_notice text NOT NULL DEFAULT 'For your security, never share your password, transaction PIN or OTP with anyone.',
      assignment_mode varchar(32) NOT NULL DEFAULT 'manual' CHECK(assignment_mode IN ('manual','round_robin','least_active','department')),
      working_days jsonb NOT NULL DEFAULT '[1,2,3,4,5]'::jsonb, opening_time time NOT NULL DEFAULT '09:00', closing_time time NOT NULL DEFAULT '17:00',
      holiday_dates jsonb NOT NULL DEFAULT '[]'::jsonb, emergency_support_enabled boolean NOT NULL DEFAULT false,
      email_subject_template varchar(200) NOT NULL DEFAULT 'ALPA GALAXY Support {reference}',
      updated_by uuid REFERENCES admins(id), updated_at timestamptz NOT NULL DEFAULT now()
    );
    INSERT INTO support_settings(id) VALUES(1);
    CREATE TABLE support_quick_replies (
      id bigserial PRIMARY KEY, title varchar(100) NOT NULL, content varchar(2000) NOT NULL,
      enabled boolean NOT NULL DEFAULT true, created_by uuid REFERENCES admins(id),
      created_at timestamptz NOT NULL DEFAULT now(), updated_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE admin_support_notifications (
      id bigserial PRIMARY KEY, event_key varchar(200) NOT NULL UNIQUE,
      conversation_id uuid NOT NULL REFERENCES support_conversations(id), title varchar(120) NOT NULL,
      message varchar(500) NOT NULL, created_at timestamptz NOT NULL DEFAULT now(), read_at timestamptz
    );
    CREATE INDEX admin_support_notifications_unread ON admin_support_notifications(id DESC) WHERE read_at IS NULL;
    CREATE TABLE support_agent_invites (
      admin_id uuid PRIMARY KEY REFERENCES admins(id), token_hash varchar(64) NOT NULL UNIQUE,
      expires_at timestamptz NOT NULL, used_at timestamptz, created_by uuid NOT NULL REFERENCES admins(id),
      created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE TABLE support_audit_events (
      id bigserial PRIMARY KEY, conversation_id uuid REFERENCES support_conversations(id), actor_id uuid,
      actor_type varchar(16) NOT NULL, action varchar(80) NOT NULL, metadata jsonb NOT NULL DEFAULT '{}',
      created_at timestamptz NOT NULL DEFAULT now()
    );
    CREATE FUNCTION support_audit_conversation_fn() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF TG_OP='INSERT' THEN
        INSERT INTO support_audit_events(conversation_id,actor_id,actor_type,action,metadata)
          VALUES(NEW.id,NEW.customer_id,'customer','conversation_created',jsonb_build_object('status',NEW.status,'category',NEW.category));
      ELSIF NEW.status IS DISTINCT FROM OLD.status OR NEW.assigned_agent_id IS DISTINCT FROM OLD.assigned_agent_id OR NEW.priority IS DISTINCT FROM OLD.priority THEN
        INSERT INTO support_audit_events(conversation_id,actor_id,actor_type,action,metadata)
          VALUES(NEW.id,NEW.assigned_agent_id,'system','conversation_updated',jsonb_build_object('status',NEW.status,'assigned_agent_id',NEW.assigned_agent_id,'priority',NEW.priority));
      END IF;
      RETURN NEW;
    END $$;
    CREATE TRIGGER support_conversation_audit AFTER INSERT OR UPDATE ON support_conversations
      FOR EACH ROW EXECUTE FUNCTION support_audit_conversation_fn();
    CREATE FUNCTION support_audit_message_fn() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      INSERT INTO support_audit_events(conversation_id,actor_id,actor_type,action,metadata)
        VALUES(NEW.conversation_id,NEW.sender_id,NEW.sender_type,'message_created',jsonb_build_object('message_id',NEW.id,'message_type',NEW.message_type));
      RETURN NEW;
    END $$;
    CREATE TRIGGER support_message_audit AFTER INSERT ON support_messages
      FOR EACH ROW EXECUTE FUNCTION support_audit_message_fn();
    """)


def downgrade():
    op.execute("""
    DO $$ BEGIN
      IF EXISTS(SELECT 1 FROM support_messages) OR EXISTS(SELECT 1 FROM support_conversations) THEN
        RAISE EXCEPTION 'Support conversation records are retained and cannot be dropped';
      END IF;
    END $$;
    DROP TRIGGER support_message_audit ON support_messages; DROP FUNCTION support_audit_message_fn();
    DROP TRIGGER support_conversation_audit ON support_conversations; DROP FUNCTION support_audit_conversation_fn();
    DROP TABLE support_audit_events; DROP TABLE support_agent_invites; DROP TABLE admin_support_notifications; DROP TABLE support_quick_replies; DROP TABLE support_settings; DROP TABLE support_ws_tickets;
    DROP TABLE support_agent_availability; DROP TABLE support_attachments; DROP TABLE support_ratings;
    DROP TABLE support_internal_notes; DROP TABLE support_read_receipts; DROP TABLE support_assignments;
    DROP TABLE support_idempotency; DROP TABLE support_messages; DROP TABLE support_conversations;
    DROP TABLE support_categories;
    """)
