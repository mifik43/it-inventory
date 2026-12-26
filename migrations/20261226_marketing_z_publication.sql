CREATE UNIQUE INDEX IF NOT EXISTS uq_marketing_content_id_org ON marketing_content(id, organization_id);
CREATE TABLE IF NOT EXISTS marketing_publishers (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
    name VARCHAR(200) NOT NULL,
    channel VARCHAR(30) NOT NULL,
    target VARCHAR(100) NOT NULL,
    encrypted_token TEXT NOT NULL,
    active BOOLEAN NOT NULL DEFAULT TRUE,
    version INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    CONSTRAINT uq_marketing_publisher_id_org UNIQUE (id, organization_id),
    CONSTRAINT uq_marketing_publisher_target UNIQUE (organization_id, channel, target),
    CONSTRAINT ck_marketing_publisher_channel CHECK (channel IN ('telegram','max')),
    CONSTRAINT ck_marketing_publisher_version CHECK (version >= 1)
);
CREATE INDEX IF NOT EXISTS ix_marketing_publishers_organization_id ON marketing_publishers(organization_id);
CREATE TABLE IF NOT EXISTS marketing_publications (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
    content_id INTEGER NOT NULL,
    publisher_id INTEGER NOT NULL,
    content_version INTEGER NOT NULL,
    publisher_version INTEGER NOT NULL,
    body TEXT NOT NULL,
    channel VARCHAR(30) NOT NULL,
    target VARCHAR(100) NOT NULL,
    publisher_name VARCHAR(200) NOT NULL,
    status VARCHAR(20) NOT NULL DEFAULT 'queued',
    version INTEGER NOT NULL DEFAULT 1,
    request_key VARCHAR(36) NOT NULL UNIQUE,
    requested_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    requested_name VARCHAR(200) NOT NULL,
    requested_at TIMESTAMP NOT NULL,
    scheduled_at TIMESTAMP NOT NULL,
    started_at TIMESTAMP,
    finished_at TIMESTAMP,
    provider_id VARCHAR(250) NOT NULL DEFAULT '',
    error_code VARCHAR(100) NOT NULL DEFAULT '',
    resolution TEXT NOT NULL DEFAULT '',
    CONSTRAINT fk_marketing_publication_content_org FOREIGN KEY (content_id, organization_id) REFERENCES marketing_content(id, organization_id) ON DELETE RESTRICT,
    CONSTRAINT fk_marketing_publication_publisher_org FOREIGN KEY (publisher_id, organization_id) REFERENCES marketing_publishers(id, organization_id) ON DELETE RESTRICT,
    CONSTRAINT ck_marketing_publication_status CHECK (status IN ('queued','processing','succeeded','failed','unknown','cancelled')),
    CONSTRAINT ck_marketing_publication_version CHECK (version >= 1)
);
CREATE INDEX IF NOT EXISTS ix_marketing_publications_organization_id ON marketing_publications(organization_id);
CREATE INDEX IF NOT EXISTS ix_marketing_publications_content_id ON marketing_publications(content_id);
CREATE INDEX IF NOT EXISTS ix_marketing_publications_publisher_id ON marketing_publications(publisher_id);
CREATE INDEX IF NOT EXISTS ix_marketing_publication_due ON marketing_publications(status, scheduled_at, id);
CREATE UNIQUE INDEX IF NOT EXISTS uq_marketing_publication_active ON marketing_publications(content_id) WHERE status IN ('queued','processing','unknown','succeeded');
