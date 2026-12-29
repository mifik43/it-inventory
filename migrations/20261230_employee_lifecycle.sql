BEGIN;
CREATE TABLE IF NOT EXISTS employee_lifecycles (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
    destination_org_id INTEGER REFERENCES organizations(id) ON DELETE RESTRICT,
    employee_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    employee_name VARCHAR(200) NOT NULL,
    assignee_id INTEGER NOT NULL REFERENCES users(id) ON DELETE RESTRICT,
    assignee_name VARCHAR(200) NOT NULL,
    kind VARCHAR(16) NOT NULL CONSTRAINT ck_employee_lifecycle_kind CHECK (kind IN ('admission','transfer','offboarding')),
    state VARCHAR(12) NOT NULL DEFAULT 'active' CONSTRAINT ck_employee_lifecycle_state CHECK (state IN ('active','completed','cancelled')),
    version INTEGER NOT NULL DEFAULT 1 CONSTRAINT ck_employee_lifecycle_version CHECK (version >= 1),
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    closed_at TIMESTAMP WITHOUT TIME ZONE,
    CONSTRAINT ck_employee_lifecycle_destination CHECK ((kind = 'transfer' AND destination_org_id IS NOT NULL AND destination_org_id <> organization_id) OR (kind <> 'transfer' AND destination_org_id IS NULL)),
    CONSTRAINT ck_employee_lifecycle_closed CHECK ((state = 'active' AND closed_at IS NULL) OR (state <> 'active' AND closed_at IS NOT NULL))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_employee_lifecycle_active_employee ON employee_lifecycles(employee_id) WHERE state = 'active';
CREATE INDEX IF NOT EXISTS ix_employee_lifecycle_source_state ON employee_lifecycles(organization_id, state, id);
CREATE INDEX IF NOT EXISTS ix_employee_lifecycle_destination_state ON employee_lifecycles(destination_org_id, state, id);
CREATE TABLE IF NOT EXISTS employee_lifecycle_steps (
    case_id INTEGER NOT NULL REFERENCES employee_lifecycles(id) ON DELETE RESTRICT,
    code VARCHAR(32) NOT NULL,
    position INTEGER NOT NULL CONSTRAINT ck_employee_lifecycle_step_position CHECK (position BETWEEN 1 AND 12),
    state VARCHAR(12) NOT NULL DEFAULT 'pending' CONSTRAINT ck_employee_lifecycle_step_state CHECK (state IN ('pending','confirmed')),
    confirmed_at TIMESTAMP WITHOUT TIME ZONE,
    actor_id INTEGER,
    actor_name VARCHAR(100),
    evidence_no BIGINT,
    evidence_kind VARCHAR(12),
    CONSTRAINT ck_employee_lifecycle_step_evidence CHECK ((evidence_kind IS NULL AND evidence_no IS NULL) OR (evidence_kind IS NOT NULL AND evidence_no IS NOT NULL AND evidence_kind IN ('act','warehouse') AND evidence_no > 0)),
    PRIMARY KEY (case_id, code),
    CONSTRAINT uq_employee_lifecycle_step_position UNIQUE (case_id, position),
    CONSTRAINT ck_employee_lifecycle_step_confirmation CHECK ((state = 'pending' AND confirmed_at IS NULL AND actor_id IS NULL AND actor_name IS NULL AND evidence_no IS NULL AND evidence_kind IS NULL) OR (state = 'confirmed' AND confirmed_at IS NOT NULL AND actor_id IS NOT NULL AND actor_name IS NOT NULL))
);
CREATE TABLE IF NOT EXISTS employee_lifecycle_events (
    id SERIAL PRIMARY KEY,
    case_id INTEGER NOT NULL REFERENCES employee_lifecycles(id) ON DELETE RESTRICT,
    actor_id INTEGER NOT NULL,
    actor_name VARCHAR(100) NOT NULL,
    action VARCHAR(12) NOT NULL CONSTRAINT ck_employee_lifecycle_event_action CHECK (action IN ('create','confirm','reassign','complete','cancel')),
    step_code VARCHAR(32),
    assignee_id INTEGER,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_employee_lifecycle_event_case ON employee_lifecycle_events(case_id, id);
COMMIT;
