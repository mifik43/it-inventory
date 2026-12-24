BEGIN;

CREATE TABLE IF NOT EXISTS warehouse_items (
    id SERIAL NOT NULL,
    organization_id INTEGER NOT NULL,
    name VARCHAR(200) NOT NULL,
    category VARCHAR(20) NOT NULL,
    unit VARCHAR(20) NOT NULL,
    quantity INTEGER NOT NULL,
    minimum INTEGER NOT NULL,
    PRIMARY KEY (id),
    CONSTRAINT uq_warehouse_item_name UNIQUE (organization_id, name),
    CONSTRAINT ck_warehouse_nonnegative CHECK (quantity >= 0 AND minimum >= 0),
    FOREIGN KEY(organization_id) REFERENCES organizations (id)
);

CREATE TABLE IF NOT EXISTS warehouse_movements (
    id SERIAL NOT NULL,
    organization_id INTEGER NOT NULL,
    device_id INTEGER,
    item_id INTEGER,
    action VARCHAR(24) NOT NULL,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    actor_id INTEGER,
    actor_name VARCHAR(200) NOT NULL,
    employee_id INTEGER,
    employee_name VARCHAR(200),
    old_site VARCHAR(200),
    new_site VARCHAR(200),
    before TEXT,
    after TEXT NOT NULL,
    note TEXT,
    PRIMARY KEY (id),
    CONSTRAINT ck_warehouse_source CHECK ((device_id IS NULL) <> (item_id IS NULL)),
    FOREIGN KEY(organization_id) REFERENCES organizations (id),
    FOREIGN KEY(device_id) REFERENCES devices (id),
    FOREIGN KEY(item_id) REFERENCES warehouse_items (id),
    FOREIGN KEY(actor_id) REFERENCES users (id) ON DELETE SET NULL,
    FOREIGN KEY(employee_id) REFERENCES users (id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS ix_warehouse_device_history ON warehouse_movements (device_id, id);

CREATE INDEX IF NOT EXISTS ix_warehouse_item_history ON warehouse_movements (item_id, id);

CREATE INDEX IF NOT EXISTS ix_warehouse_org_history ON warehouse_movements (organization_id, id);

COMMIT;
