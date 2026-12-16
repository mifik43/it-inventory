BEGIN;

CREATE TABLE IF NOT EXISTS chat_read_cursor (
    user_id integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    room_id integer NOT NULL REFERENCES chat_room(id) ON DELETE CASCADE,
    message_id integer NOT NULL DEFAULT 0 CHECK (message_id >= 0),
    updated_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, room_id)
);

COMMIT;