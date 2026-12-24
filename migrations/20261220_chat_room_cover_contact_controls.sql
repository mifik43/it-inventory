BEGIN;

ALTER TABLE chat_room ADD COLUMN IF NOT EXISTS cover_image bytea;
ALTER TABLE chat_room ADD COLUMN IF NOT EXISTS cover_mime varchar(40);
ALTER TABLE chat_contact ADD COLUMN IF NOT EXISTS nickname varchar(120);
ALTER TABLE chat_contact ADD COLUMN IF NOT EXISTS is_blocked boolean NOT NULL DEFAULT false;

COMMIT;