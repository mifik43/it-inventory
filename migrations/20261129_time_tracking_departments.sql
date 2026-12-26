BEGIN;

CREATE TABLE IF NOT EXISTS tt_departments (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    name VARCHAR(200) NOT NULL,
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_tt_departments_org_name UNIQUE (organization_id, name)
);

DO $$
BEGIN
    IF pg_catalog.pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid='public.tt_departments'::regclass)) = current_user THEN
        CREATE INDEX IF NOT EXISTS ix_tt_departments_organization_id ON tt_departments(organization_id);
    END IF;
END $$;

DO $$
BEGIN
    IF pg_catalog.pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid='public.tt_employees'::regclass)) = current_user THEN
        ALTER TABLE tt_employees
            ADD COLUMN IF NOT EXISTS department_id INTEGER REFERENCES tt_departments(id) ON DELETE SET NULL;
        CREATE INDEX IF NOT EXISTS ix_tt_employees_department_id ON tt_employees(department_id);

        ALTER TABLE tt_employees
            ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id) ON DELETE SET NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_tt_employees_user_id
            ON tt_employees(user_id) WHERE user_id IS NOT NULL;
        CREATE INDEX IF NOT EXISTS ix_tt_employees_user_id ON tt_employees(user_id);
    END IF;
END $$;

COMMIT;