CREATE TABLE IF NOT EXISTS device_monitors (
    device_id INTEGER PRIMARY KEY REFERENCES devices(id) ON DELETE CASCADE,
    organization_id INTEGER NOT NULL REFERENCES organizations(id),
    token_hash VARCHAR(64) NOT NULL UNIQUE,
    timeout_minutes INTEGER NOT NULL,
    auto_ticket BOOLEAN NOT NULL DEFAULT FALSE,
    state VARCHAR(10) NOT NULL DEFAULT 'waiting',
    last_signal TIMESTAMP,
    deadline TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_device_monitors_organization_id ON device_monitors(organization_id);
CREATE INDEX IF NOT EXISTS ix_device_monitors_deadline ON device_monitors(deadline);

CREATE TABLE IF NOT EXISTS device_outages (
    id SERIAL PRIMARY KEY,
    device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    organization_id INTEGER NOT NULL REFERENCES organizations(id),
    started_at TIMESTAMP NOT NULL,
    ended_at TIMESTAMP,
    reason VARCHAR(16) NOT NULL,
    stopped BOOLEAN NOT NULL DEFAULT FALSE,
    ticket_id INTEGER REFERENCES helpdesk_tickets(id) ON DELETE SET NULL
);
CREATE INDEX IF NOT EXISTS ix_device_outage_history ON device_outages(device_id, organization_id, started_at);
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_device_outage ON device_outages(device_id) WHERE ended_at IS NULL;
ALTER TABLE helpdesk_events ADD COLUMN IF NOT EXISTS source VARCHAR(24);
