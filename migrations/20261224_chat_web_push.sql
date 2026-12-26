BEGIN;

ALTER TABLE chat_room_preference ADD COLUMN IF NOT EXISTS push_muted boolean NOT NULL DEFAULT false;

CREATE TABLE IF NOT EXISTS chat_push_subscription (
    endpoint_hash varchar(64) PRIMARY KEY,
    session_hash varchar(64) NOT NULL UNIQUE,
    user_id integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    credential_stamp varchar(64) NOT NULL,
    endpoint text NOT NULL,
    p256dh varchar(100) NOT NULL,
    auth varchar(32) NOT NULL,
    expires_at timestamp NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_chat_push_subscription_user_id ON chat_push_subscription(user_id);
CREATE INDEX IF NOT EXISTS ix_chat_push_subscription_expires_at ON chat_push_subscription(expires_at);

COMMIT;
