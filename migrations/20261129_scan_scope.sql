BEGIN;

DO $$
BEGIN
    IF pg_catalog.pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid='public.whitelist_networks'::regclass)) = current_user THEN
        ALTER TABLE whitelist_networks ADD COLUMN IF NOT EXISTS organization_id INTEGER REFERENCES organizations(id);
        CREATE INDEX IF NOT EXISTS ix_whitelist_networks_organization_id ON whitelist_networks (organization_id);
    END IF;
END $$;

DO $$
BEGIN
    IF pg_catalog.pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid='public.scan_tasks'::regclass)) = current_user THEN
        ALTER TABLE scan_tasks ADD COLUMN IF NOT EXISTS organization_id INTEGER REFERENCES organizations(id);
        CREATE INDEX IF NOT EXISTS ix_scan_tasks_organization_id ON scan_tasks (organization_id);
        ALTER TABLE scan_tasks ADD COLUMN IF NOT EXISTS password_entry_id INTEGER REFERENCES password_entries(id) ON DELETE SET NULL;
    END IF;
END $$;

COMMIT;
