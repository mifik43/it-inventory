BEGIN;

CREATE TABLE IF NOT EXISTS chat_folder (
    id serial PRIMARY KEY,
    user_id integer NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    name varchar(40) NOT NULL,
    name_key varchar(120) NOT NULL,
    revision integer NOT NULL DEFAULT 1 CHECK (revision > 0),
    CONSTRAINT uq_chat_folder_name UNIQUE (user_id, name_key)
);
CREATE INDEX IF NOT EXISTS ix_chat_folder_user_id ON chat_folder(user_id);

CREATE TABLE IF NOT EXISTS chat_folder_room (
    folder_id integer NOT NULL REFERENCES chat_folder(id) ON DELETE CASCADE,
    room_id integer NOT NULL REFERENCES chat_room(id) ON DELETE CASCADE,
    PRIMARY KEY (folder_id, room_id)
);
CREATE INDEX IF NOT EXISTS ix_chat_folder_room_room_id ON chat_folder_room(room_id);

COMMIT;
