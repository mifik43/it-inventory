CREATE TABLE IF NOT EXISTS device_profiles (
    device_id INTEGER NOT NULL REFERENCES devices(id) ON DELETE CASCADE,
    organization_id INTEGER NOT NULL REFERENCES organizations(id),
    received_at TIMESTAMP NOT NULL,
    low_space BOOLEAN NOT NULL,
    data JSON NOT NULL,
    changes JSON NOT NULL,
    PRIMARY KEY (device_id, organization_id)
);
