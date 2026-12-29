CREATE TABLE IF NOT EXISTS itsm_problems (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id),
    title VARCHAR(160) NOT NULL,
    cause TEXT NOT NULL DEFAULT '',
    workaround TEXT NOT NULL DEFAULT '',
    prevention TEXT NOT NULL DEFAULT '',
    status VARCHAR(16) NOT NULL DEFAULT 'investigating',
    version INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER NOT NULL,
    updated_by INTEGER NOT NULL,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    verified_incident_count INTEGER,
    verified_by INTEGER,
    verified_at TIMESTAMP WITHOUT TIME ZONE,
    CONSTRAINT ck_itsm_problem_status CHECK (status IN ('investigating','known_error','resolved')),
    CONSTRAINT ck_itsm_problem_version CHECK (version >= 1),
    CONSTRAINT ck_itsm_problem_verification CHECK ((status = 'resolved' AND verified_by IS NOT NULL AND verified_at IS NOT NULL AND verified_incident_count IS NOT NULL AND verified_incident_count >= 1) OR (status <> 'resolved' AND verified_by IS NULL AND verified_at IS NULL AND verified_incident_count IS NULL))
);
CREATE INDEX IF NOT EXISTS ix_itsm_problem_queue ON itsm_problems(organization_id,status,updated_at);
CREATE TABLE IF NOT EXISTS itsm_problem_incidents (
    id SERIAL PRIMARY KEY,
    problem_id INTEGER NOT NULL REFERENCES itsm_problems(id) ON DELETE CASCADE,
    ticket_id INTEGER NOT NULL UNIQUE REFERENCES helpdesk_tickets(id) ON DELETE CASCADE,
    linked_by INTEGER NOT NULL,
    linked_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    verified_closed_at TIMESTAMP WITHOUT TIME ZONE
);
CREATE INDEX IF NOT EXISTS ix_itsm_problem_incident_problem ON itsm_problem_incidents(problem_id);
