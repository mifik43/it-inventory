BEGIN;
CREATE TABLE IF NOT EXISTS cmdb_items (
	id SERIAL NOT NULL,
	organization_id INTEGER NOT NULL,
	kind VARCHAR(12) NOT NULL,
	name VARCHAR(160),
	device_id INTEGER,
	provider_id INTEGER,
	site_id INTEGER,
	network_id INTEGER,
	kkm_id VARCHAR(128),
	PRIMARY KEY (id),
	CONSTRAINT uq_cmdb_item_org_id UNIQUE (organization_id, id),
	CONSTRAINT uq_cmdb_service_name UNIQUE (organization_id, name),
	CONSTRAINT uq_cmdb_device_id UNIQUE (organization_id, device_id),
	CONSTRAINT uq_cmdb_provider_id UNIQUE (organization_id, provider_id),
	CONSTRAINT uq_cmdb_site_id UNIQUE (organization_id, site_id),
	CONSTRAINT uq_cmdb_network_id UNIQUE (organization_id, network_id),
	CONSTRAINT uq_cmdb_kkm_id UNIQUE (organization_id, kkm_id),
	CONSTRAINT ck_cmdb_item_shape CHECK ((kind = 'service' AND name IS NOT NULL AND device_id IS NULL AND provider_id IS NULL AND site_id IS NULL AND network_id IS NULL AND kkm_id IS NULL) OR (kind = 'device' AND name IS NULL AND device_id IS NOT NULL AND provider_id IS NULL AND site_id IS NULL AND network_id IS NULL AND kkm_id IS NULL) OR (kind = 'provider' AND name IS NULL AND device_id IS NULL AND provider_id IS NOT NULL AND site_id IS NULL AND network_id IS NULL AND kkm_id IS NULL) OR (kind = 'site' AND name IS NULL AND device_id IS NULL AND provider_id IS NULL AND site_id IS NOT NULL AND network_id IS NULL AND kkm_id IS NULL) OR (kind = 'network' AND name IS NULL AND device_id IS NULL AND provider_id IS NULL AND site_id IS NULL AND network_id IS NOT NULL AND kkm_id IS NULL) OR (kind = 'kkm' AND name IS NULL AND device_id IS NULL AND provider_id IS NULL AND site_id IS NULL AND network_id IS NULL AND kkm_id IS NOT NULL)),
	CONSTRAINT ck_cmdb_item_name CHECK (name IS NULL OR length(name) BETWEEN 1 AND 160),
	FOREIGN KEY(organization_id) REFERENCES organizations (id),
	FOREIGN KEY(device_id) REFERENCES devices (id) ON DELETE RESTRICT,
	FOREIGN KEY(provider_id) REFERENCES providers (id) ON DELETE RESTRICT,
	FOREIGN KEY(site_id) REFERENCES inventory_sites (id) ON DELETE RESTRICT,
	FOREIGN KEY(network_id) REFERENCES ip_subnets (id) ON DELETE RESTRICT,
	FOREIGN KEY(kkm_id) REFERENCES kkm_registry_objects (object_id) ON DELETE RESTRICT
);
CREATE INDEX IF NOT EXISTS ix_cmdb_items_device_id ON cmdb_items (device_id);
CREATE INDEX IF NOT EXISTS ix_cmdb_items_kkm_id ON cmdb_items (kkm_id);
CREATE INDEX IF NOT EXISTS ix_cmdb_items_network_id ON cmdb_items (network_id);
CREATE INDEX IF NOT EXISTS ix_cmdb_items_organization_id ON cmdb_items (organization_id);
CREATE INDEX IF NOT EXISTS ix_cmdb_items_provider_id ON cmdb_items (provider_id);
CREATE INDEX IF NOT EXISTS ix_cmdb_items_site_id ON cmdb_items (site_id);
CREATE TABLE IF NOT EXISTS cmdb_dependencies (
	id SERIAL NOT NULL,
	organization_id INTEGER NOT NULL,
	upstream_id INTEGER NOT NULL,
	dependent_id INTEGER NOT NULL,
	PRIMARY KEY (id),
	CONSTRAINT fk_cmdb_edge_upstream FOREIGN KEY(organization_id, upstream_id) REFERENCES cmdb_items (organization_id, id) ON DELETE CASCADE,
	CONSTRAINT fk_cmdb_edge_dependent FOREIGN KEY(organization_id, dependent_id) REFERENCES cmdb_items (organization_id, id) ON DELETE CASCADE,
	CONSTRAINT uq_cmdb_edge UNIQUE (organization_id, upstream_id, dependent_id),
	CONSTRAINT ck_cmdb_edge_no_self CHECK (upstream_id != dependent_id)
);
CREATE INDEX IF NOT EXISTS ix_cmdb_edge_dependent ON cmdb_dependencies (organization_id, dependent_id);
COMMIT;
