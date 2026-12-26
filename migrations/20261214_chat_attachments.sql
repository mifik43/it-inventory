-- Encrypted, chunked chat attachments (up to 200 MiB per file).
BEGIN;
CREATE TABLE IF NOT EXISTS chat_attachment (
    id varchar(32) PRIMARY KEY,
    room_id integer NOT NULL REFERENCES chat_room(id) ON DELETE CASCADE,
    sender_id integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    message_id integer UNIQUE REFERENCES chat_message(id) ON DELETE CASCADE,
    chunk_count integer NOT NULL CHECK (chunk_count BETWEEN 1 AND 800),
    size_bytes bigint NOT NULL CHECK (size_bytes BETWEEN 1 AND 209715200),
    uploaded_chunks integer NOT NULL DEFAULT 0,
    complete boolean NOT NULL DEFAULT false,
    created_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_chat_attachment_room_id ON chat_attachment(room_id);
CREATE TABLE IF NOT EXISTS chat_attachment_chunk (
    attachment_id varchar(32) NOT NULL REFERENCES chat_attachment(id) ON DELETE CASCADE,
    chunk_index integer NOT NULL CHECK (chunk_index BETWEEN 0 AND 799),
    ciphertext bytea NOT NULL,
    PRIMARY KEY (attachment_id, chunk_index)
);
COMMIT;