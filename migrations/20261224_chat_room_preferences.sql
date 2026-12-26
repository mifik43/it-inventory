BEGIN;

CREATE TABLE IF NOT EXISTS chat_room_preference (
    user_id integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    room_id integer NOT NULL REFERENCES chat_room(id) ON DELETE CASCADE,
    state varchar(10) NOT NULL DEFAULT 'normal'
        CHECK (state IN ('normal', 'pinned', 'archived')),
    updated_at timestamp NOT NULL DEFAULT CURRENT_TIMESTAMP,
    PRIMARY KEY (user_id, room_id)
);

CREATE INDEX IF NOT EXISTS ix_chat_room_preference_room_id
    ON chat_room_preference(room_id);

COMMIT;
