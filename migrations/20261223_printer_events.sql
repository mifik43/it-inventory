CREATE TABLE IF NOT EXISTS printer_events (
    id SERIAL PRIMARY KEY,
    device_id INTEGER NOT NULL REFERENCES devices(id),
    movement_id INTEGER UNIQUE REFERENCES warehouse_movements(id),
    action VARCHAR(16) NOT NULL,
    cartridge VARCHAR(200),
    meter INTEGER,
    note TEXT,
    actor_name VARCHAR(200) NOT NULL,
    created_at TIMESTAMP NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_printer_events_device ON printer_events(device_id, id);
