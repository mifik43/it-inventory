CREATE TABLE IF NOT EXISTS itsm_helpdesk_solutions (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id),
    source_ticket_id INTEGER NOT NULL UNIQUE REFERENCES helpdesk_tickets(id) ON DELETE CASCADE,
    title VARCHAR(160) NOT NULL,
    keywords VARCHAR(240) NOT NULL,
    solution TEXT NOT NULL,
    status VARCHAR(12) NOT NULL DEFAULT 'draft',
    version INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER NOT NULL,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    updated_by INTEGER NOT NULL,
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    approved_by INTEGER,
    approved_at TIMESTAMP WITHOUT TIME ZONE,
    verified_closed_at TIMESTAMP WITHOUT TIME ZONE,
    CONSTRAINT ck_itsm_solution_status CHECK (status IN ('draft', 'published', 'retired')),
    CONSTRAINT ck_itsm_solution_version CHECK (version >= 1),
    CONSTRAINT ck_itsm_solution_independent CHECK (approved_by IS NULL OR approved_by <> created_by),
    CONSTRAINT ck_itsm_solution_approval CHECK (
        (status = 'published' AND approved_by IS NOT NULL AND approved_at IS NOT NULL AND verified_closed_at IS NOT NULL)
        OR (status <> 'published' AND approved_by IS NULL AND approved_at IS NULL AND verified_closed_at IS NULL)
    )
);
CREATE INDEX IF NOT EXISTS ix_itsm_solution_org_status
ON itsm_helpdesk_solutions(organization_id, status, updated_at);

CREATE TABLE IF NOT EXISTS itsm_helpdesk_solution_reuses (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id),
    ticket_id INTEGER NOT NULL UNIQUE REFERENCES helpdesk_tickets(id) ON DELETE CASCADE,
    solution_id INTEGER NOT NULL REFERENCES itsm_helpdesk_solutions(id) ON DELETE CASCADE,
    solution_version INTEGER NOT NULL,
    verified_closed_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    linked_by INTEGER NOT NULL,
    linked_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    CONSTRAINT ck_itsm_reuse_version CHECK (solution_version >= 1)
);
CREATE INDEX IF NOT EXISTS ix_itsm_reuse_org_solution ON itsm_helpdesk_solution_reuses(organization_id, solution_id);
