"""Organization-scoped approved changes and durable automation deferrals."""
from models import db


class Change(db.Model):
    __tablename__ = 'itsm_changes'
    __table_args__ = (
        db.Index('ix_itsm_change_org_status_window', 'organization_id', 'status', 'window_start', 'window_end'),
        db.CheckConstraint("status IN ('draft','review','approved','in_progress','completed','rollback','cancelled')", name='ck_itsm_change_status'),
        db.CheckConstraint("risk IN ('low','medium','high')", name='ck_itsm_change_risk'),
        db.CheckConstraint('window_end > window_start', name='ck_itsm_change_window'),
        db.CheckConstraint('revision > 0', name='ck_itsm_change_revision'),
        db.CheckConstraint('approved_by IS NULL OR approved_by <> creator_id', name='ck_itsm_change_approval'),
        db.CheckConstraint('started_at IS NULL OR (approved_at IS NOT NULL AND started_at >= approved_at AND started_at >= window_start AND started_at < window_end)', name='ck_itsm_change_start'),
        db.CheckConstraint('ended_at IS NULL OR started_at IS NULL OR ended_at >= started_at', name='ck_itsm_change_end'),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, nullable=False)
    creator_id = db.Column(db.Integer, nullable=False)
    status = db.Column(db.String(16), nullable=False, default='draft')
    revision = db.Column(db.Integer, nullable=False, default=1)
    title = db.Column(db.String(200), nullable=False)
    risk = db.Column(db.String(8), nullable=False)
    risk_reason = db.Column(db.Text, nullable=False)
    impact = db.Column(db.Text, nullable=False)
    plan = db.Column(db.Text, nullable=False)
    rollback_plan = db.Column(db.Text, nullable=False)
    checklist = db.Column(db.JSON, nullable=False)
    window_start = db.Column(db.DateTime, nullable=False)
    window_end = db.Column(db.DateTime, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False)
    approved_by = db.Column(db.Integer)
    approved_at = db.Column(db.DateTime)
    started_at = db.Column(db.DateTime)
    ended_at = db.Column(db.DateTime)
    assets = db.relationship('ChangeAsset', order_by='ChangeAsset.kind, ChangeAsset.resource_id', cascade='all, delete-orphan')


class ChangeAsset(db.Model):
    __tablename__ = 'itsm_change_assets'
    __table_args__ = (
        db.Index('ix_itsm_change_asset_lookup', 'organization_id', 'kind', 'resource_id', 'change_id'),
        db.CheckConstraint("kind IN ('device','provider','kkm')", name='ck_itsm_change_asset_kind'),
    )
    change_id = db.Column(db.Integer, db.ForeignKey('itsm_changes.id', ondelete='CASCADE'), primary_key=True)
    kind = db.Column(db.String(12), primary_key=True)
    resource_id = db.Column(db.String(128), primary_key=True)
    organization_id = db.Column(db.Integer, nullable=False)
    label = db.Column(db.String(250), nullable=False)
    site_id = db.Column(db.Integer)
    binding_revision = db.Column(db.String(64))


class ChangeEvent(db.Model):
    __tablename__ = 'itsm_change_events'
    __table_args__ = (db.Index('ix_itsm_change_events_order', 'change_id', 'id'),)
    id = db.Column(db.Integer, primary_key=True)
    change_id = db.Column(db.Integer, db.ForeignKey('itsm_changes.id', ondelete='RESTRICT'), nullable=False)
    organization_id = db.Column(db.Integer, nullable=False)
    actor_id = db.Column(db.Integer, nullable=False)
    actor = db.Column(db.String(100), nullable=False)
    action = db.Column(db.String(24), nullable=False)
    note = db.Column(db.String(1000), nullable=False, default='')
    created_at = db.Column(db.DateTime, nullable=False)
    revision = db.Column(db.Integer, nullable=False)
    snapshot = db.Column(db.JSON)  # Immutable submitted/approved plan, scoped to this organization.


class ChangeDeferral(db.Model):
    __tablename__ = 'itsm_change_deferrals'
    __table_args__ = (
        db.Index('ix_itsm_change_deferral_pending', 'source_kind', 'released_at', 'source_id'),
        db.Index('ix_itsm_change_deferral_change', 'change_id', 'source_kind'),
        db.CheckConstraint("source_kind IN ('device','provider','kkm')", name='ck_itsm_change_deferral_kind'),
    )
    source_kind = db.Column(db.String(12), primary_key=True)
    source_id = db.Column(db.Integer, primary_key=True)
    change_id = db.Column(db.Integer, db.ForeignKey('itsm_changes.id', ondelete='RESTRICT'), nullable=False)
    organization_id = db.Column(db.Integer, nullable=False)
    resource_id = db.Column(db.String(128), nullable=False)
    observed_at = db.Column(db.DateTime, nullable=False)
    deferred_at = db.Column(db.DateTime, nullable=False)
    auto_deferred = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    released_at = db.Column(db.DateTime)
    release_reason = db.Column(db.String(24))
