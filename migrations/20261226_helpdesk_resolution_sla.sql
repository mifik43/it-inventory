-- No historical backfill: before activation the resolution SLA was not defined.
ALTER TABLE helpdesk_tickets ADD COLUMN IF NOT EXISTS resolution_due_at TIMESTAMP WITHOUT TIME ZONE;
CREATE INDEX IF NOT EXISTS ix_helpdesk_resolution
    ON helpdesk_tickets (organization_id, status, resolution_due_at);
