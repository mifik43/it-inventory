CREATE TABLE IF NOT EXISTS it_purchase_receipts (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id),
    purchase_id INTEGER NOT NULL REFERENCES it_purchases(id),
    movement_id INTEGER NOT NULL UNIQUE REFERENCES warehouse_movements(id),
    kind VARCHAR(16) NOT NULL,
    quantity INTEGER,
    unit VARCHAR(20),
    request_key VARCHAR(36) NOT NULL UNIQUE,
    fingerprint VARCHAR(64) NOT NULL,
    actor_id INTEGER NOT NULL,
    created_at TIMESTAMP NOT NULL,
    CONSTRAINT ck_purchase_receipt_quantity CHECK (quantity IS NULL OR quantity > 0),
    CONSTRAINT ck_purchase_receipt_kind CHECK (kind IN ('device', 'new_item', 'item', 'link'))
);
CREATE INDEX IF NOT EXISTS ix_purchase_receipt_org_purchase ON it_purchase_receipts (organization_id, purchase_id, id);
