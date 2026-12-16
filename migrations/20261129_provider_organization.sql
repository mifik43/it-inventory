BEGIN;

DO $$
BEGIN
    IF to_regclass('public.providers') IS NOT NULL
       AND pg_catalog.pg_get_userbyid(
            (SELECT relowner FROM pg_class WHERE oid = 'public.providers'::regclass)
       ) = current_user THEN
        ALTER TABLE providers
            ADD COLUMN IF NOT EXISTS organization_id INTEGER
            REFERENCES organizations(id) ON DELETE SET NULL;

        CREATE INDEX IF NOT EXISTS ix_providers_organization_id
            ON providers (organization_id);
    ELSE
        RAISE NOTICE 'Migration 20261129_provider_organization.sql skipped: current database role is not owner of public.providers';
    END IF;
END $$;

COMMIT;