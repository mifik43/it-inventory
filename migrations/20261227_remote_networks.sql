CREATE TABLE IF NOT EXISTS remote_allowed_networks (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id),
    cidr VARCHAR(49) NOT NULL,
    label VARCHAR(150) NOT NULL DEFAULT '',
    is_active BOOLEAN NOT NULL DEFAULT TRUE,
    version INTEGER NOT NULL DEFAULT 1,
    updated_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
    CONSTRAINT uq_remote_network_org_cidr UNIQUE (organization_id, cidr),
    CONSTRAINT ck_remote_network_version CHECK (version >= 1)
);
CREATE INDEX IF NOT EXISTS ix_remote_allowed_networks_organization_id ON remote_allowed_networks(organization_id);
CREATE TABLE IF NOT EXISTS remote_network_changes (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL,
    rule_id INTEGER NOT NULL,
    actor_id INTEGER NOT NULL,
    actor VARCHAR(100) NOT NULL,
    action VARCHAR(16) NOT NULL,
    previous_cidr VARCHAR(49),
    cidr VARCHAR(49) NOT NULL,
    previous_active BOOLEAN,
    is_active BOOLEAN NOT NULL,
    label VARCHAR(150) NOT NULL DEFAULT '',
    created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
);
CREATE INDEX IF NOT EXISTS ix_remote_network_change_org_time ON remote_network_changes(organization_id, created_at);
