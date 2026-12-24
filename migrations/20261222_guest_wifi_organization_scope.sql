BEGIN;

ALTER TABLE guest_wifi
    ADD COLUMN IF NOT EXISTS organization_id integer REFERENCES organizations(id);

CREATE INDEX IF NOT EXISTS ix_guest_wifi_organization_id
    ON guest_wifi (organization_id);

COMMIT;