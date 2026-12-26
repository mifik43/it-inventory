CREATE TABLE IF NOT EXISTS news_posts (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER REFERENCES organizations(id) ON DELETE RESTRICT,
    title VARCHAR(200) NOT NULL,
    body TEXT NOT NULL,
    author_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    author_name VARCHAR(200) NOT NULL,
    created_at TIMESTAMP NOT NULL,
    updated_at TIMESTAMP NOT NULL,
    published_at TIMESTAMP,
    pinned BOOLEAN NOT NULL DEFAULT FALSE,
    version INTEGER NOT NULL DEFAULT 1,
    CONSTRAINT ck_news_pin_published CHECK (NOT pinned OR published_at IS NOT NULL),
    CONSTRAINT ck_news_version CHECK (version >= 1)
);
CREATE INDEX IF NOT EXISTS ix_news_org_feed ON news_posts(organization_id, pinned, published_at, id);
