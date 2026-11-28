-- Additive migration for PostgreSQL. Does not rewrite messages or account keys.
BEGIN;
CREATE TABLE IF NOT EXISTS chat_device_pairing (
    id varchar(32) PRIMARY KEY,
    user_id integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    public_key varchar(44) NOT NULL,
    claim_hash varchar(64) NOT NULL,
    expires bigint NOT NULL,
    envelope varchar(108)
);
CREATE INDEX IF NOT EXISTS ix_chat_device_pairing_user_id ON chat_device_pairing(user_id);
CREATE INDEX IF NOT EXISTS ix_chat_device_pairing_expires ON chat_device_pairing(expires);
COMMIT;
