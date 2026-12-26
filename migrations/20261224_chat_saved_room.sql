BEGIN;

ALTER TABLE chat_room ADD COLUMN IF NOT EXISTS saved_owner_id integer REFERENCES users(id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_chat_room_saved_owner ON chat_room(saved_owner_id);

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint WHERE conname = 'ck_chat_room_saved_private'
        AND conrelid = 'chat_room'::regclass
    ) THEN
        ALTER TABLE chat_room ADD CONSTRAINT ck_chat_room_saved_private CHECK (
            saved_owner_id IS NULL OR (
                saved_owner_id = creator_id AND is_private IS TRUE
                AND is_group IS FALSE AND is_broadcast IS FALSE AND community_id IS NULL
            )
        );
    END IF;
END $$;

COMMIT;
