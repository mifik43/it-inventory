CREATE TABLE IF NOT EXISTS audit_events (
    id SERIAL PRIMARY KEY,
    created_at TIMESTAMP NOT NULL,
    organization_id INTEGER,
    actor_id INTEGER NOT NULL,
    actor VARCHAR(100) NOT NULL,
    resource VARCHAR(64) NOT NULL,
    record_id INTEGER NOT NULL,
    action VARCHAR(32) NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_audit_org_time ON audit_events(organization_id, created_at, id);
CREATE INDEX IF NOT EXISTS ix_audit_time ON audit_events(created_at, id);
