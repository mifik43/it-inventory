CREATE INDEX IF NOT EXISTS ix_service_asset_due ON service_deadlines (organization_id, device_id, kind, archived, due_on);
CREATE UNIQUE INDEX IF NOT EXISTS uq_active_asset_deadline ON service_deadlines (organization_id, device_id, kind)
WHERE NOT archived AND device_id IS NOT NULL AND kind IN ('warranty', 'replacement');
