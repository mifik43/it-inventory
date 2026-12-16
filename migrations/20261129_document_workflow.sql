BEGIN;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_tables WHERE schemaname='public' AND tablename='tt_employees')
       AND pg_catalog.pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid='public.tt_employees'::regclass)) = current_user THEN
        ALTER TABLE tt_employees
            ADD COLUMN IF NOT EXISTS user_id INTEGER REFERENCES users(id) ON DELETE SET NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS uq_tt_employees_user_id
            ON tt_employees(user_id) WHERE user_id IS NOT NULL;
    END IF;
END $$;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_tables WHERE schemaname='public' AND tablename='doc_approval_steps')
       THEN
        ALTER TABLE public.doc_approval_steps
            ADD COLUMN IF NOT EXISTS due_at TIMESTAMP;
        ALTER TABLE public.doc_approval_steps
            ADD COLUMN IF NOT EXISTS position VARCHAR(100);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS doc_route_templates (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    name VARCHAR(200) NOT NULL,
    created_by INTEGER NOT NULL REFERENCES users(id),
    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);
DO $$
BEGIN
    IF pg_catalog.pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid='public.doc_route_templates'::regclass)) = current_user THEN
        CREATE INDEX IF NOT EXISTS ix_doc_route_templates_organization_id ON doc_route_templates(organization_id);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS doc_route_template_steps (
    id SERIAL PRIMARY KEY,
    template_id INTEGER NOT NULL REFERENCES doc_route_templates(id) ON DELETE CASCADE,
    order_index INTEGER NOT NULL DEFAULT 0,
    position VARCHAR(100) NOT NULL,
    deadline_days INTEGER NOT NULL DEFAULT 3 CHECK (deadline_days BETWEEN 1 AND 365)
);
DO $$
BEGIN
    IF pg_catalog.pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid='public.doc_route_template_steps'::regclass)) = current_user THEN
        CREATE INDEX IF NOT EXISTS ix_doc_route_template_steps_template_id ON doc_route_template_steps(template_id);
    END IF;
END $$;

CREATE TABLE IF NOT EXISTS doc_notifications (
    id SERIAL PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    document_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    message VARCHAR(500) NOT NULL,
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    read_at TIMESTAMP
);
DO $$
BEGIN
    IF pg_catalog.pg_get_userbyid((SELECT relowner FROM pg_class WHERE oid='public.doc_notifications'::regclass)) = current_user THEN
        CREATE INDEX IF NOT EXISTS ix_doc_notifications_user_id ON doc_notifications(user_id);
        CREATE INDEX IF NOT EXISTS ix_doc_notifications_document_id ON doc_notifications(document_id);
    END IF;
END $$;

COMMIT;