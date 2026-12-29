BEGIN;
CREATE TABLE IF NOT EXISTS recurring_task_templates (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
    title VARCHAR(200) NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    kind VARCHAR(20) NOT NULL CONSTRAINT ck_recurring_kind CHECK (kind IN ('maintenance','backup','license','other')),
    priority VARCHAR(50) NOT NULL DEFAULT 'средний' CONSTRAINT ck_recurring_priority CHECK (priority IN ('низкий','средний','высокий','критичный')),
    cadence VARCHAR(10) NOT NULL CONSTRAINT ck_recurring_cadence CHECK (cadence IN ('daily','weekly','monthly')),
    anchor_day INTEGER NOT NULL CONSTRAINT ck_recurring_anchor CHECK (anchor_day BETWEEN 1 AND 31),
    due_days INTEGER NOT NULL CONSTRAINT ck_recurring_due_days CHECK (due_days BETWEEN 0 AND 365),
    next_run DATE NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    escalation_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    creator_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    assignee_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    blocked_reason VARCHAR(40),
    retry_after TIMESTAMP WITHOUT TIME ZONE,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    version INTEGER NOT NULL DEFAULT 1 CONSTRAINT ck_recurring_version CHECK (version >= 1)
);
CREATE INDEX IF NOT EXISTS ix_recurring_task_templates_organization_id ON recurring_task_templates(organization_id);
CREATE INDEX IF NOT EXISTS ix_recurring_due_templates ON recurring_task_templates(enabled, next_run, id);
CREATE TABLE IF NOT EXISTS recurring_task_occurrences (
    id SERIAL PRIMARY KEY,
    template_id INTEGER NOT NULL REFERENCES recurring_task_templates(id) ON DELETE RESTRICT,
    organization_id INTEGER NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
    scheduled_on DATE NOT NULL,
    todo_id INTEGER UNIQUE REFERENCES todos(id) ON DELETE SET NULL,
    assignee_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    escalation_enabled BOOLEAN NOT NULL DEFAULT TRUE,
    escalated_at TIMESTAMP WITHOUT TIME ZONE,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    CONSTRAINT uq_recurring_occurrence_date UNIQUE (template_id, scheduled_on)
);
CREATE INDEX IF NOT EXISTS ix_recurring_occurrence_escalation ON recurring_task_occurrences(escalated_at, escalation_enabled);
CREATE INDEX IF NOT EXISTS ix_recurring_occurrence_org_date ON recurring_task_occurrences(organization_id, scheduled_on, id);
COMMIT;
