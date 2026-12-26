CREATE TABLE IF NOT EXISTS marketing_assets (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id) ON DELETE RESTRICT,
    title VARCHAR(200) NOT NULL,
    category VARCHAR(30) NOT NULL,
    tags VARCHAR(300) NOT NULL DEFAULT '',
    description TEXT NOT NULL DEFAULT '',
    archived BOOLEAN NOT NULL DEFAULT FALSE,
    latest_number INTEGER NOT NULL DEFAULT 1,
    version INTEGER NOT NULL DEFAULT 1,
    created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    CONSTRAINT uq_marketing_asset_id_org UNIQUE (id, organization_id),
    CONSTRAINT ck_marketing_asset_version CHECK (latest_number >= 1 AND version >= 1)
);
CREATE INDEX IF NOT EXISTS ix_marketing_assets_organization_id ON marketing_assets(organization_id);
CREATE TABLE IF NOT EXISTS marketing_asset_versions (
    id SERIAL PRIMARY KEY,
    asset_id INTEGER NOT NULL,
    organization_id INTEGER NOT NULL,
    number INTEGER NOT NULL,
    storage_key VARCHAR(32) NOT NULL UNIQUE,
    filename VARCHAR(200) NOT NULL,
    kind VARCHAR(20) NOT NULL,
    size_bytes BIGINT NOT NULL,
    sha256 VARCHAR(64) NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    request_key VARCHAR(36) NOT NULL UNIQUE,
    uploaded_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    uploader_name VARCHAR(200) NOT NULL,
    created_at TIMESTAMP NOT NULL,
    CONSTRAINT fk_marketing_asset_version_org FOREIGN KEY (asset_id, organization_id) REFERENCES marketing_assets(id, organization_id) ON DELETE RESTRICT,
    CONSTRAINT uq_marketing_asset_version_id_asset_org UNIQUE (id, asset_id, organization_id),
    CONSTRAINT uq_marketing_asset_version_number UNIQUE (asset_id, number),
    CONSTRAINT ck_marketing_asset_file_size CHECK (number >= 1 AND size_bytes > 0)
);
CREATE INDEX IF NOT EXISTS ix_marketing_asset_versions_asset_id ON marketing_asset_versions(asset_id);
CREATE INDEX IF NOT EXISTS ix_marketing_asset_versions_organization_id ON marketing_asset_versions(organization_id);
CREATE TABLE IF NOT EXISTS marketing_content_assets (
    content_id INTEGER NOT NULL,
    asset_id INTEGER NOT NULL,
    organization_id INTEGER NOT NULL,
    version_id INTEGER NOT NULL,
    attached_at TIMESTAMP NOT NULL,
    PRIMARY KEY (content_id, asset_id),
    CONSTRAINT fk_marketing_link_content_org FOREIGN KEY (content_id, organization_id) REFERENCES marketing_content(id, organization_id) ON DELETE RESTRICT,
    CONSTRAINT fk_marketing_link_version_org FOREIGN KEY (version_id, asset_id, organization_id) REFERENCES marketing_asset_versions(id, asset_id, organization_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS ix_marketing_content_assets_version_id ON marketing_content_assets(version_id);
CREATE TABLE IF NOT EXISTS marketing_observations (
    id SERIAL PRIMARY KEY,
    content_id INTEGER NOT NULL,
    organization_id INTEGER NOT NULL,
    observed_on DATE NOT NULL,
    views BIGINT,
    reach BIGINT,
    reactions BIGINT,
    comments BIGINT,
    shares BIGINT,
    clicks BIGINT,
    leads BIGINT,
    spend_kopecks BIGINT,
    revenue_kopecks BIGINT,
    note TEXT NOT NULL DEFAULT '',
    recorded_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
    recorder_name VARCHAR(200) NOT NULL,
    request_key VARCHAR(36) NOT NULL UNIQUE,
    created_at TIMESTAMP NOT NULL,
    CONSTRAINT fk_marketing_observation_content_org FOREIGN KEY (content_id, organization_id) REFERENCES marketing_content(id, organization_id) ON DELETE RESTRICT,
    CONSTRAINT ck_marketing_observation_nonnegative CHECK (views >= 0 AND reach >= 0 AND reactions >= 0 AND comments >= 0 AND shares >= 0 AND clicks >= 0 AND leads >= 0 AND spend_kopecks >= 0 AND revenue_kopecks >= 0)
);
CREATE INDEX IF NOT EXISTS ix_marketing_observation_latest ON marketing_observations(content_id, observed_on, id);
CREATE INDEX IF NOT EXISTS ix_marketing_observation_org_date ON marketing_observations(organization_id, observed_on);
