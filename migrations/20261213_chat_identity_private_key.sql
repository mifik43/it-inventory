-- Enables automatic key recovery for authenticated users.
-- The private key itself is Fernet-encrypted by the application before storage.
BEGIN;
ALTER TABLE chat_identity
    ADD COLUMN IF NOT EXISTS private_key_encrypted text;
COMMIT;