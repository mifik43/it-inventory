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
DO $$
BEGIN
    IF pg_catalog.pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid = 'public.chat_device_pairing'::regclass)) = current_user THEN
        IF NOT EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = 'public'
              AND tablename = 'chat_device_pairing'
              AND indexname = 'ix_chat_device_pairing_user_id'
        ) THEN
            CREATE INDEX ix_chat_device_pairing_user_id ON chat_device_pairing(user_id);
        END IF;

        IF NOT EXISTS (
            SELECT 1 FROM pg_indexes
            WHERE schemaname = 'public'
              AND tablename = 'chat_device_pairing'
              AND indexname = 'ix_chat_device_pairing_expires'
        ) THEN
            CREATE INDEX ix_chat_device_pairing_expires ON chat_device_pairing(expires);
        END IF;
    END IF;
END $$;
COMMIT;
