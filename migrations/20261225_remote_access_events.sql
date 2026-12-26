-- Only non-secret historical metadata. No sessions, passwords, payloads, or tokens.
CREATE TABLE IF NOT EXISTS remote_access_events (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL,
    actor_id INTEGER NOT NULL,
    actor VARCHAR(100) NOT NULL,
    device_id INTEGER NOT NULL,
    device_name VARCHAR(200) NOT NULL,
    profile_id INTEGER NOT NULL,
    profile_name VARCHAR(200) NOT NULL,
    protocol VARCHAR(3) NOT NULL,
    hostname VARCHAR(255) NOT NULL,
    port INTEGER NOT NULL,
    profile_version VARCHAR(64) NOT NULL,
    kind VARCHAR(16) NOT NULL,
    outcome VARCHAR(32) NOT NULL,
    duration_ms INTEGER,
    created_at TIMESTAMP NOT NULL,
    CONSTRAINT ck_remote_event_kind CHECK (kind IN ('launch', 'diagnostic'))
);
CREATE INDEX IF NOT EXISTS ix_remote_event_org_time ON remote_access_events(organization_id, created_at, id);
CREATE INDEX IF NOT EXISTS ix_remote_event_actor_time ON remote_access_events(actor_id, kind, created_at);
CREATE INDEX IF NOT EXISTS ix_remote_event_profile_time ON remote_access_events(profile_id, kind, created_at);
