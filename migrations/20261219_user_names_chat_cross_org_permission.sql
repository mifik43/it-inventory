BEGIN;

ALTER TABLE users ADD COLUMN IF NOT EXISTS last_name varchar(100);
ALTER TABLE users ADD COLUMN IF NOT EXISTS first_name varchar(100);
ALTER TABLE users ADD COLUMN IF NOT EXISTS patronymic varchar(100);

-- Preserve existing display names and extract surname, first name and patronymic.
UPDATE users
SET last_name = split_part(btrim(full_name), ' ', 1),
    first_name = split_part(btrim(full_name), ' ', 2),
    patronymic = nullif(substring(btrim(full_name) from '^[^ ]+ [^ ]+ (.*)$'), '')
WHERE full_name IS NOT NULL
  AND btrim(full_name) <> ''
  AND (last_name IS NULL OR first_name IS NULL);

-- Permission rows are registered by create_roles_tables after SQL migrations.
COMMIT;