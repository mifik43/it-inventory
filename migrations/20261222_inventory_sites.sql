-- Links are explicit. Existing inventory and vault records stay unchanged.

BEGIN;

CREATE TABLE IF NOT EXISTS inventory_sites (
    id SERIAL NOT NULL,
    organization_id INTEGER NOT NULL,
    name VARCHAR(200) NOT NULL,
    city VARCHAR(100),
    address VARCHAR(300),
    contact_person VARCHAR(200),
    phone VARCHAR(50),
    notes TEXT,
    archived BOOLEAN DEFAULT false NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_site_org_name UNIQUE (organization_id, name),
    FOREIGN KEY(organization_id) REFERENCES organizations (id)
);

CREATE TABLE IF NOT EXISTS site_devices (
    site_id INTEGER NOT NULL,
    resource_id INTEGER NOT NULL,
    PRIMARY KEY (site_id, resource_id),
    FOREIGN KEY(site_id) REFERENCES inventory_sites (id) ON DELETE CASCADE,
    FOREIGN KEY(resource_id) REFERENCES devices (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_site_devices_resource_id ON site_devices (resource_id);

CREATE TABLE IF NOT EXISTS site_providers (
    site_id INTEGER NOT NULL,
    resource_id INTEGER NOT NULL,
    PRIMARY KEY (site_id, resource_id),
    FOREIGN KEY(site_id) REFERENCES inventory_sites (id) ON DELETE CASCADE,
    FOREIGN KEY(resource_id) REFERENCES providers (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_site_providers_resource_id ON site_providers (resource_id);

CREATE TABLE IF NOT EXISTS site_guest_wifi (
    site_id INTEGER NOT NULL,
    resource_id INTEGER NOT NULL,
    PRIMARY KEY (site_id, resource_id),
    FOREIGN KEY(site_id) REFERENCES inventory_sites (id) ON DELETE CASCADE,
    FOREIGN KEY(resource_id) REFERENCES guest_wifi (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_site_guest_wifi_resource_id ON site_guest_wifi (resource_id);

CREATE TABLE IF NOT EXISTS site_cubes (
    site_id INTEGER NOT NULL,
    resource_id INTEGER NOT NULL,
    PRIMARY KEY (site_id, resource_id),
    FOREIGN KEY(site_id) REFERENCES inventory_sites (id) ON DELETE CASCADE,
    FOREIGN KEY(resource_id) REFERENCES software_cubes (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_site_cubes_resource_id ON site_cubes (resource_id);

CREATE TABLE IF NOT EXISTS site_todo (
    site_id INTEGER NOT NULL,
    resource_id INTEGER NOT NULL,
    PRIMARY KEY (site_id, resource_id),
    FOREIGN KEY(site_id) REFERENCES inventory_sites (id) ON DELETE CASCADE,
    FOREIGN KEY(resource_id) REFERENCES todos (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_site_todo_resource_id ON site_todo (resource_id);

CREATE TABLE IF NOT EXISTS site_password_manager (
    site_id INTEGER NOT NULL,
    resource_id INTEGER NOT NULL,
    PRIMARY KEY (site_id, resource_id),
    FOREIGN KEY(site_id) REFERENCES inventory_sites (id) ON DELETE CASCADE,
    FOREIGN KEY(resource_id) REFERENCES password_entries (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_site_password_manager_resource_id ON site_password_manager (resource_id);

CREATE TABLE IF NOT EXISTS site_kkm (
    site_id INTEGER NOT NULL,
    resource_id VARCHAR(128) NOT NULL,
    PRIMARY KEY (site_id, resource_id),
    FOREIGN KEY(site_id) REFERENCES inventory_sites (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_site_kkm_resource_id ON site_kkm (resource_id);

COMMIT;
