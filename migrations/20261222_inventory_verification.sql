BEGIN;

CREATE TABLE IF NOT EXISTS inventory_checks (
    id SERIAL NOT NULL,
    organization_id INTEGER NOT NULL,
    site_id INTEGER NOT NULL,
    site_name VARCHAR(200) NOT NULL,
    started_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    started_by VARCHAR(200) NOT NULL,
    closed_at TIMESTAMP WITHOUT TIME ZONE,
    closed_by VARCHAR(200),
    PRIMARY KEY (id),
    FOREIGN KEY(organization_id) REFERENCES organizations (id),
    FOREIGN KEY(site_id) REFERENCES inventory_sites (id)
);

CREATE INDEX IF NOT EXISTS ix_inventory_checks_organization_id ON inventory_checks (organization_id);

CREATE UNIQUE INDEX IF NOT EXISTS uq_inventory_open_site ON inventory_checks (site_id) WHERE closed_at IS NULL;

CREATE TABLE IF NOT EXISTS inventory_lines (
    check_id INTEGER NOT NULL,
    device_number INTEGER NOT NULL,
    name VARCHAR(200) NOT NULL,
    serial_number VARCHAR(100),
    location VARCHAR(200),
    status VARCHAR(50),
    expected BOOLEAN NOT NULL,
    expected_site TEXT,
    actual_site_id INTEGER,
    actual_site VARCHAR(200),
    scanned_at TIMESTAMP WITHOUT TIME ZONE,
    scanned_by VARCHAR(200),
    note VARCHAR(500),
    PRIMARY KEY (check_id, device_number),
    FOREIGN KEY(check_id) REFERENCES inventory_checks (id) ON DELETE CASCADE
);

COMMIT;
