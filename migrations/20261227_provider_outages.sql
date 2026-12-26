-- Recorded circuit outages, organization and provider identifiers are snapshots.
CREATE TABLE IF NOT EXISTS provider_outages (
    id SERIAL PRIMARY KEY,
    provider_id INTEGER NOT NULL,
    organization_id INTEGER NOT NULL,
    provider_name VARCHAR(200) NOT NULL,
    started_at TIMESTAMP NOT NULL,
    ended_at TIMESTAMP,
    cause VARCHAR(24) NOT NULL DEFAULT 'unknown',
    opened_by INTEGER NOT NULL,
    closed_by INTEGER,
    request_key VARCHAR(36) NOT NULL UNIQUE,
    CONSTRAINT ck_provider_outage_interval CHECK (ended_at IS NULL OR ended_at >= started_at),
    CONSTRAINT ck_provider_outage_cause CHECK (cause IN ('unknown', 'provider_confirmed'))
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_provider_outage ON provider_outages(provider_id) WHERE ended_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_provider_outage_org_time ON provider_outages(organization_id, started_at);
