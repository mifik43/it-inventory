CREATE TABLE IF NOT EXISTS kkm_registry_state (
    id INTEGER PRIMARY KEY,
    initialized BOOLEAN NOT NULL DEFAULT FALSE,
    CONSTRAINT ck_kkm_registry_singleton CHECK (id = 1)
);
CREATE TABLE IF NOT EXISTS kkm_registry_objects (
    object_id VARCHAR(128) PRIMARY KEY,
    position INTEGER NOT NULL,
    encrypted_data TEXT NOT NULL
);
