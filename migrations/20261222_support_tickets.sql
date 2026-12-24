BEGIN;

CREATE TABLE IF NOT EXISTS helpdesk_tickets (
    id SERIAL NOT NULL,
    organization_id INTEGER NOT NULL,
    site_id INTEGER,
    device_id INTEGER,
    requester_id INTEGER,
    assignee_id INTEGER,
    contact VARCHAR(200),
    title VARCHAR(200) NOT NULL,
    description TEXT NOT NULL,
    priority VARCHAR(16) NOT NULL,
    status VARCHAR(16) NOT NULL,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    response_due_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    first_response_at TIMESTAMP WITHOUT TIME ZONE,
    resolved_at TIMESTAMP WITHOUT TIME ZONE,
    closed_at TIMESTAMP WITHOUT TIME ZONE,
    resolution TEXT,
    spent_minutes INTEGER NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(organization_id) REFERENCES organizations (id),
    FOREIGN KEY(site_id) REFERENCES inventory_sites (id) ON DELETE SET NULL,
    FOREIGN KEY(device_id) REFERENCES devices (id) ON DELETE SET NULL,
    FOREIGN KEY(requester_id) REFERENCES users (id) ON DELETE SET NULL,
    FOREIGN KEY(assignee_id) REFERENCES users (id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS ix_helpdesk_queue ON helpdesk_tickets (organization_id, status, updated_at);

CREATE INDEX IF NOT EXISTS ix_helpdesk_tickets_assignee_id ON helpdesk_tickets (assignee_id);

CREATE INDEX IF NOT EXISTS ix_helpdesk_tickets_device_id ON helpdesk_tickets (device_id);

CREATE INDEX IF NOT EXISTS ix_helpdesk_tickets_requester_id ON helpdesk_tickets (requester_id);

CREATE INDEX IF NOT EXISTS ix_helpdesk_tickets_site_id ON helpdesk_tickets (site_id);

CREATE TABLE IF NOT EXISTS helpdesk_events (
    id SERIAL NOT NULL,
    ticket_id INTEGER NOT NULL,
    author_id INTEGER,
    created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    changes TEXT,
    comment TEXT,
    resolution TEXT,
    minutes INTEGER NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(ticket_id) REFERENCES helpdesk_tickets (id) ON DELETE CASCADE,
    FOREIGN KEY(author_id) REFERENCES users (id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS ix_helpdesk_events_ticket_id ON helpdesk_events (ticket_id);

CREATE TABLE IF NOT EXISTS helpdesk_attachments (
    id SERIAL NOT NULL,
    event_id INTEGER NOT NULL,
    filename VARCHAR(200) NOT NULL,
    storage_key VARCHAR(32) NOT NULL,
    size_bytes INTEGER NOT NULL,
    PRIMARY KEY (id),
    FOREIGN KEY(event_id) REFERENCES helpdesk_events (id) ON DELETE CASCADE,
    UNIQUE (storage_key)
);

CREATE INDEX IF NOT EXISTS ix_helpdesk_attachments_event_id ON helpdesk_attachments (event_id);

CREATE TABLE IF NOT EXISTS helpdesk_notifications (
    event_id INTEGER NOT NULL,
    user_id INTEGER NOT NULL,
    read_at TIMESTAMP WITHOUT TIME ZONE,
    PRIMARY KEY (event_id, user_id),
    FOREIGN KEY(event_id) REFERENCES helpdesk_events (id) ON DELETE CASCADE,
    FOREIGN KEY(user_id) REFERENCES users (id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS ix_helpdesk_inbox ON helpdesk_notifications (user_id, read_at);

COMMIT;
