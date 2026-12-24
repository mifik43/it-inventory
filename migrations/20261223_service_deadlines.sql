CREATE TABLE IF NOT EXISTS service_deadlines (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id),
    site_id INTEGER REFERENCES inventory_sites(id) ON DELETE SET NULL,
    device_id INTEGER REFERENCES devices(id) ON DELETE SET NULL,
    kind VARCHAR(16) NOT NULL,
    title VARCHAR(200) NOT NULL,
    due_on DATE NOT NULL,
    interval_days INTEGER NOT NULL DEFAULT 0,
    owner VARCHAR(120),
    note TEXT,
    archived BOOLEAN NOT NULL DEFAULT FALSE,
    version INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS ix_service_due ON service_deadlines(organization_id, archived, due_on);
CREATE TABLE IF NOT EXISTS deadline_events (
    id SERIAL PRIMARY KEY,
    deadline_id INTEGER NOT NULL REFERENCES service_deadlines(id) ON DELETE CASCADE,
    author_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL,
    action VARCHAR(60) NOT NULL,
    old_due DATE,
    new_due DATE,
    result TEXT
);
CREATE INDEX IF NOT EXISTS ix_deadline_events_deadline_id ON deadline_events(deadline_id);
