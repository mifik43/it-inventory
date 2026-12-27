-- Anonymous counters, never a request log. Idempotent on clean and existing PostgreSQL.
CREATE TABLE IF NOT EXISTS security_signals (
    window_start TIMESTAMP WITHOUT TIME ZONE NOT NULL,
    kind VARCHAR(24) NOT NULL,
    count INTEGER NOT NULL,
    PRIMARY KEY (window_start, kind),
    CONSTRAINT ck_security_signal_kind CHECK (kind IN ('login_failed','auth_throttled','origin_rejected')),
    CONSTRAINT ck_security_signal_count CHECK (count BETWEEN 1 AND 1000)
);
CREATE INDEX IF NOT EXISTS ix_audit_security_notice_time ON audit_events (created_at, organization_id)
    WHERE resource = 'accounts' AND action IN ('mfa_failed','mfa_disabled');
