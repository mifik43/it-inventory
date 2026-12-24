BEGIN;

CREATE TABLE IF NOT EXISTS chat_draft (
    user_id integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    room_id integer NOT NULL REFERENCES chat_room(id) ON DELETE CASCADE,
    revision bigint NOT NULL CHECK (revision > 0 AND revision <= 9007199254740991),
    ciphertext text CHECK (ciphertext IS NULL OR length(ciphertext) <= 66668),
    updated_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, room_id)
);
CREATE INDEX IF NOT EXISTS ix_chat_draft_room_id ON chat_draft(room_id);

COMMIT;
