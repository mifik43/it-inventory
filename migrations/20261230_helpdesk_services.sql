CREATE TABLE IF NOT EXISTS helpdesk_service_catalog_settings (
    id SERIAL PRIMARY KEY,
    organization_id INTEGER NOT NULL REFERENCES organizations(id) ON DELETE CASCADE,
    code VARCHAR(16) NOT NULL,
    enabled BOOLEAN NOT NULL DEFAULT TRUE,
    revision INTEGER NOT NULL DEFAULT 1,
    updated_by INTEGER NOT NULL,
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    CONSTRAINT uq_helpdesk_service_org_code UNIQUE (organization_id, code),
    CONSTRAINT ck_helpdesk_service_code CHECK (code IN ('access','equipment','software','onboarding')),
    CONSTRAINT ck_helpdesk_service_revision CHECK (revision >= 1)
);
CREATE TABLE IF NOT EXISTS helpdesk_service_requests (
    ticket_id INTEGER PRIMARY KEY REFERENCES helpdesk_tickets(id) ON DELETE CASCADE,
    code VARCHAR(16) NOT NULL,
    catalog_revision INTEGER NOT NULL,
    schema_version INTEGER NOT NULL,
    title VARCHAR(100) NOT NULL,
    CONSTRAINT ck_helpdesk_request_code CHECK (code IN ('access','equipment','software','onboarding')),
    CONSTRAINT ck_helpdesk_request_revision CHECK (catalog_revision >= 0 AND schema_version >= 1)
);
