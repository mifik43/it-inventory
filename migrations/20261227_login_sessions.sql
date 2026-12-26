CREATE TABLE IF NOT EXISTS login_sessions (
    token_hash VARCHAR(64) PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    expires_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_login_sessions_user_id ON login_sessions(user_id);
CREATE INDEX IF NOT EXISTS ix_login_sessions_expires_at ON login_sessions(expires_at);

-- Pre-registry subscriptions have no valid login session and must be renewed.
DELETE FROM chat_push_subscription WHERE NOT EXISTS (
    SELECT 1 FROM login_sessions WHERE token_hash = chat_push_subscription.session_hash
);
