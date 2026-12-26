CREATE TABLE IF NOT EXISTS kkm_allowed_destinations (
    id SERIAL PRIMARY KEY,
    network VARCHAR(18) NOT NULL,
    port INTEGER NOT NULL,
    legacy_http BOOLEAN NOT NULL DEFAULT FALSE,
    auto_repair BOOLEAN NOT NULL DEFAULT FALSE,
    CONSTRAINT uq_kkm_destination UNIQUE (network, port),
    CONSTRAINT ck_kkm_destination_port CHECK (port BETWEEN 1 AND 65535)
);
CREATE TABLE IF NOT EXISTS kkm_security_events (
    id SERIAL PRIMARY KEY,
    actor_id INTEGER,
    object_id VARCHAR(128),
    action VARCHAR(32) NOT NULL,
    result VARCHAR(32) NOT NULL,
    destination VARCHAR(128),
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_kkm_security_events_created_at ON kkm_security_events(created_at);
