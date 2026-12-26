CREATE TABLE IF NOT EXISTS ip_subnets (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id),
    name VARCHAR(120) NOT NULL,
    cidr VARCHAR(50) NOT NULL,
    vlan INTEGER,
    gateway VARCHAR(45),
    UNIQUE (organization_id, cidr)
);
CREATE TABLE IF NOT EXISTS ip_reservations (
    id SERIAL PRIMARY KEY,
    subnet_id INTEGER NOT NULL REFERENCES ip_subnets(id),
    address VARCHAR(45) NOT NULL,
    purpose VARCHAR(200) NOT NULL,
    created_at TIMESTAMP NOT NULL,
    UNIQUE (subnet_id, address)
);
