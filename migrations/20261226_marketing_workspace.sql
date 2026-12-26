CREATE TABLE IF NOT EXISTS marketing_campaigns (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
    name VARCHAR(200) NOT NULL,
    goal TEXT NOT NULL DEFAULT '',
    starts_on DATE,
    ends_on DATE,
    archived BOOLEAN NOT NULL DEFAULT FALSE,
    version INTEGER NOT NULL DEFAULT 1,
    request_key VARCHAR(36) NOT NULL UNIQUE,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    CONSTRAINT uq_marketing_campaign_org_name UNIQUE (organization_id, name),
    CONSTRAINT uq_marketing_campaign_id_org UNIQUE (id, organization_id),
    CONSTRAINT ck_marketing_campaign_version CHECK (version >= 1),
    CONSTRAINT ck_marketing_campaign_dates CHECK (starts_on IS NULL OR ends_on IS NULL OR starts_on <= ends_on)
);
CREATE INDEX IF NOT EXISTS ix_marketing_campaigns_organization_id ON marketing_campaigns(organization_id);
CREATE TABLE IF NOT EXISTS marketing_content (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
    campaign_id INTEGER,
    title VARCHAR(200) NOT NULL,
    brief TEXT NOT NULL DEFAULT '',
    body TEXT NOT NULL DEFAULT '',
    channel VARCHAR(30) NOT NULL,
    format VARCHAR(30) NOT NULL,
    assignee_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    due_on DATE,
    planned_at TIMESTAMP,
    asset_url VARCHAR(2048) NOT NULL DEFAULT '',
    publication_url VARCHAR(2048) NOT NULL DEFAULT '',
    published_at TIMESTAMP,
    status VARCHAR(20) NOT NULL DEFAULT 'draft',
    version INTEGER NOT NULL DEFAULT 1,
    request_key VARCHAR(36) NOT NULL UNIQUE,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    CONSTRAINT fk_marketing_content_campaign_org FOREIGN KEY (campaign_id, organization_id) REFERENCES marketing_campaigns(id, organization_id) ON DELETE RESTRICT,
    CONSTRAINT ck_marketing_content_status CHECK (status IN ('draft','review','revision','approved','planned','published','cancelled')),
    CONSTRAINT ck_marketing_content_version CHECK (version >= 1),
    CONSTRAINT ck_marketing_content_plan CHECK (status != 'planned' OR planned_at IS NOT NULL),
    CONSTRAINT ck_marketing_content_published CHECK (status != 'published' OR published_at IS NOT NULL)
);
CREATE INDEX IF NOT EXISTS ix_marketing_content_campaign_id ON marketing_content(campaign_id);
CREATE INDEX IF NOT EXISTS ix_marketing_content_assignee_id ON marketing_content(assignee_id);
CREATE INDEX IF NOT EXISTS ix_marketing_content_queue ON marketing_content(organization_id, status, due_on);
CREATE INDEX IF NOT EXISTS ix_marketing_content_calendar ON marketing_content(organization_id, planned_at);
CREATE TABLE IF NOT EXISTS marketing_content_events (
    id SERIAL PRIMARY KEY,
    content_id INTEGER NOT NULL REFERENCES marketing_content(id) ON DELETE RESTRICT,
    actor_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    actor_name VARCHAR(200) NOT NULL,
    action VARCHAR(50) NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    created_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_marketing_content_events_content_id ON marketing_content_events(content_id);
