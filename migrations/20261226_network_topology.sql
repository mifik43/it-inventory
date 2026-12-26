-- Preserve legacy graph relationships, but require explicit confirmation before drawing them as verified.
ALTER TABLE IF EXISTS network_graph_devices ADD COLUMN IF NOT EXISTS parent_confirmed BOOLEAN NOT NULL DEFAULT FALSE;
ALTER TABLE IF EXISTS network_graph_devices ADD COLUMN IF NOT EXISTS inventory_device_id INTEGER REFERENCES devices(id) ON DELETE SET NULL;
CREATE INDEX IF NOT EXISTS ix_network_graph_devices_inventory_device_id ON network_graph_devices(inventory_device_id);
