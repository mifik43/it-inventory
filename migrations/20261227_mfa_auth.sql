CREATE TABLE IF NOT EXISTS mfa_credentials (
    user_id INTEGER PRIMARY KEY REFERENCES users(id) ON DELETE CASCADE,
    secret_encrypted TEXT NOT NULL,
    last_counter BIGINT NOT NULL,
    enabled_at TIMESTAMP NOT NULL
);
CREATE TABLE IF NOT EXISTS mfa_recovery_codes (
    user_id INTEGER NOT NULL REFERENCES mfa_credentials(user_id) ON DELETE CASCADE,
    digest VARCHAR(64) NOT NULL,
    PRIMARY KEY (user_id, digest)
);
CREATE TABLE IF NOT EXISTS mfa_challenges (
    token_hash VARCHAR(64) PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    purpose VARCHAR(12) NOT NULL,
    credential_stamp VARCHAR(64) NOT NULL,
    expires_at TIMESTAMP NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    secret_encrypted TEXT
);
CREATE INDEX IF NOT EXISTS ix_mfa_challenges_user_id ON mfa_challenges(user_id);
CREATE INDEX IF NOT EXISTS ix_mfa_challenges_expires_at ON mfa_challenges(expires_at);
