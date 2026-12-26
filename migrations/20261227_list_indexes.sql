-- Bounded scope and stable pagination for the high-volume lists.
-- Idempotent across upgrades; no existing data or columns are changed.
DO $$
BEGIN
    IF to_regclass('providers') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS ix_providers_org_created_id ON providers (organization_id, created_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS ix_providers_created_id ON providers (created_at DESC, id DESC);
    END IF;
    IF to_regclass('todos') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS ix_todos_org_completed_due ON todos (organization_id, is_completed, due_date);
    END IF;
    IF to_regclass('tt_records') IS NOT NULL THEN
        CREATE INDEX IF NOT EXISTS ix_tt_records_org_date_checkin_id ON tt_records (organization_id, work_date DESC, check_in_at DESC, id DESC);
        CREATE INDEX IF NOT EXISTS ix_tt_records_employee_date ON tt_records (employee_id, work_date DESC);
    END IF;
END $$;
