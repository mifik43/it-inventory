CREATE TABLE IF NOT EXISTS itsm_changes (
  id SERIAL PRIMARY KEY,
  organization_id INTEGER NOT NULL,
  creator_id INTEGER NOT NULL,
  status VARCHAR(16) NOT NULL,
  revision INTEGER NOT NULL,
  title VARCHAR(200) NOT NULL,
  risk VARCHAR(8) NOT NULL,
  risk_reason TEXT NOT NULL,
  impact TEXT NOT NULL,
  plan TEXT NOT NULL,
  rollback_plan TEXT NOT NULL,
  checklist JSON NOT NULL,
  window_start TIMESTAMP WITHOUT TIME ZONE NOT NULL,
  window_end TIMESTAMP WITHOUT TIME ZONE NOT NULL,
  created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
  updated_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
  approved_by INTEGER,
  approved_at TIMESTAMP WITHOUT TIME ZONE,
  started_at TIMESTAMP WITHOUT TIME ZONE,
  ended_at TIMESTAMP WITHOUT TIME ZONE,
  CONSTRAINT ck_itsm_change_status CHECK (status IN ('draft','review','approved','in_progress','completed','rollback','cancelled')),
  CONSTRAINT ck_itsm_change_risk CHECK (risk IN ('low','medium','high')),
  CONSTRAINT ck_itsm_change_window CHECK (window_end > window_start),
  CONSTRAINT ck_itsm_change_revision CHECK (revision > 0),
  CONSTRAINT ck_itsm_change_approval CHECK (approved_by IS NULL OR approved_by <> creator_id),
  CONSTRAINT ck_itsm_change_start CHECK (started_at IS NULL OR (approved_at IS NOT NULL AND started_at >= approved_at AND started_at >= window_start AND started_at < window_end)),
  CONSTRAINT ck_itsm_change_end CHECK (ended_at IS NULL OR started_at IS NULL OR ended_at >= started_at)
);
CREATE INDEX IF NOT EXISTS ix_itsm_change_org_status_window ON itsm_changes(organization_id,status,window_start,window_end);
CREATE TABLE IF NOT EXISTS itsm_change_assets (
  change_id INTEGER NOT NULL REFERENCES itsm_changes(id) ON DELETE CASCADE,
  kind VARCHAR(12) NOT NULL,
  resource_id VARCHAR(128) NOT NULL,
  organization_id INTEGER NOT NULL,
  label VARCHAR(250) NOT NULL,
  site_id INTEGER,
  binding_revision VARCHAR(64),
  PRIMARY KEY (change_id, kind, resource_id),
  CONSTRAINT ck_itsm_change_asset_kind CHECK (kind IN ('device','provider','kkm'))
);
CREATE INDEX IF NOT EXISTS ix_itsm_change_asset_lookup ON itsm_change_assets(organization_id,kind,resource_id,change_id);
CREATE TABLE IF NOT EXISTS itsm_change_events (
  id SERIAL PRIMARY KEY,
  change_id INTEGER NOT NULL REFERENCES itsm_changes(id) ON DELETE RESTRICT,
  organization_id INTEGER NOT NULL,
  actor_id INTEGER NOT NULL,
  actor VARCHAR(100) NOT NULL,
  action VARCHAR(24) NOT NULL,
  note VARCHAR(1000) NOT NULL,
  created_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
  revision INTEGER NOT NULL,
  snapshot JSON
);
ALTER TABLE itsm_change_events ADD COLUMN IF NOT EXISTS snapshot JSON;
CREATE INDEX IF NOT EXISTS ix_itsm_change_events_order ON itsm_change_events(change_id,id);
CREATE TABLE IF NOT EXISTS itsm_change_deferrals (
  source_kind VARCHAR(12) NOT NULL,
  source_id INTEGER NOT NULL,
  change_id INTEGER NOT NULL REFERENCES itsm_changes(id) ON DELETE RESTRICT,
  organization_id INTEGER NOT NULL,
  resource_id VARCHAR(128) NOT NULL,
  observed_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
  deferred_at TIMESTAMP WITHOUT TIME ZONE NOT NULL,
  auto_deferred BOOLEAN NOT NULL DEFAULT FALSE,
  released_at TIMESTAMP WITHOUT TIME ZONE,
  release_reason VARCHAR(24),
  PRIMARY KEY(source_kind,source_id),
  CONSTRAINT ck_itsm_change_deferral_kind CHECK (source_kind IN ('device','provider','kkm'))
);
CREATE INDEX IF NOT EXISTS ix_itsm_change_deferral_pending ON itsm_change_deferrals(source_kind,released_at,source_id);
CREATE INDEX IF NOT EXISTS ix_itsm_change_deferral_change ON itsm_change_deferrals(change_id,source_kind);
