BEGIN;

-- app.py runs SQL migrations before db.create_all(). Existing installations
-- get new columns here; fresh installations get the ORM-defined schema below.
-- PostgreSQL requires table ownership for ALTER TABLE, so skip safely when
-- the application role is not the owner of an existing table.
DO $$
BEGIN
    IF to_regclass('public.wtware_configs') IS NOT NULL
       AND pg_catalog.pg_get_userbyid(
            (SELECT relowner FROM pg_class WHERE oid = 'public.wtware_configs'::regclass)
       ) = current_user THEN
        ALTER TABLE public.wtware_configs
            ADD COLUMN IF NOT EXISTS platform VARCHAR(20) NOT NULL DEFAULT 'wtware';
        ALTER TABLE public.wtware_configs
            ADD COLUMN IF NOT EXISTS connection_protocol VARCHAR(10) NOT NULL DEFAULT 'rdp';
    ELSE
        RAISE NOTICE 'Migration 20261129_wtware_profiles.sql skipped: public.wtware_configs does not exist or current database role is not its owner';
    END IF;
END $$;

COMMIT;