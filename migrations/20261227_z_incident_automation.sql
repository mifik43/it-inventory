CREATE TABLE IF NOT EXISTS provider_outage_automation (
  provider_id INTEGER PRIMARY KEY REFERENCES providers(id) ON DELETE CASCADE,
  organization_id INTEGER NOT NULL,
  actor_id INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS provider_outage_tickets (
  outage_id INTEGER PRIMARY KEY REFERENCES provider_outages(id) ON DELETE CASCADE,
  ticket_id INTEGER UNIQUE REFERENCES helpdesk_tickets(id) ON DELETE SET NULL
);
CREATE TABLE IF NOT EXISTS kkm_incident_watches (
  object_id VARCHAR(128) PRIMARY KEY,
  organization_id INTEGER NOT NULL,
  site_id INTEGER NOT NULL REFERENCES inventory_sites(id) ON DELETE CASCADE,
  revision VARCHAR(64) NOT NULL,
  actor_id INTEGER NOT NULL,
  configured_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
  last_finished TIMESTAMP WITHOUT TIME ZONE,
  suspect_at TIMESTAMP WITHOUT TIME ZONE
);
CREATE INDEX IF NOT EXISTS ix_kkm_incident_watches_organization_id ON kkm_incident_watches(organization_id);
CREATE TABLE IF NOT EXISTS kkm_incidents (
  id SERIAL PRIMARY KEY,
  object_id VARCHAR(128) NOT NULL,
  object_name VARCHAR(200) NOT NULL,
  site_id INTEGER NOT NULL,
  organization_id INTEGER NOT NULL,
  started_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
  confirmed_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
  ended_at TIMESTAMP WITHOUT TIME ZONE,
  stopped BOOLEAN NOT NULL DEFAULT FALSE,
  ticket_id INTEGER UNIQUE REFERENCES helpdesk_tickets(id) ON DELETE SET NULL,
  CONSTRAINT ck_kkm_incident_end CHECK (ended_at IS NULL OR ended_at >= confirmed_at)
);
CREATE UNIQUE INDEX IF NOT EXISTS uq_open_kkm_incident ON kkm_incidents(object_id) WHERE ended_at IS NULL;
CREATE INDEX IF NOT EXISTS ix_kkm_incident_org_time ON kkm_incidents(organization_id, started_at);
CREATE INDEX IF NOT EXISTS ix_kkm_incident_history ON kkm_incidents(object_id, organization_id, started_at);
