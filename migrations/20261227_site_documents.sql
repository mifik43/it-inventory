-- Explicit passport-document links. Source deletion removes only the link.
CREATE TABLE IF NOT EXISTS site_documents (
    site_id INTEGER NOT NULL REFERENCES inventory_sites(id) ON DELETE CASCADE,
    resource_id INTEGER NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    PRIMARY KEY (site_id, resource_id)
);
CREATE INDEX IF NOT EXISTS ix_site_documents_resource_id ON site_documents(resource_id);
