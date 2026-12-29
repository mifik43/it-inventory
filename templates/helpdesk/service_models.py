"""Per-organization publication flags and immutable service request identity."""
from models import db


class ServiceCatalogSetting(db.Model):
    __tablename__ = 'helpdesk_service_catalog_settings'
    __table_args__ = (
        db.UniqueConstraint('organization_id', 'code', name='uq_helpdesk_service_org_code'),
        db.CheckConstraint("code IN ('access','equipment','software','onboarding')", name='ck_helpdesk_service_code'),
        db.CheckConstraint('revision >= 1', name='ck_helpdesk_service_revision'),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organizations.id', ondelete='CASCADE'), nullable=False)
    code = db.Column(db.String(16), nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())
    revision = db.Column(db.Integer, nullable=False, default=1, server_default='1')
    updated_by = db.Column(db.Integer, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False)


class ServiceRequest(db.Model):
    __tablename__ = 'helpdesk_service_requests'
    __table_args__ = (
        db.CheckConstraint("code IN ('access','equipment','software','onboarding')", name='ck_helpdesk_request_code'),
        db.CheckConstraint('catalog_revision >= 0 AND schema_version >= 1', name='ck_helpdesk_request_revision'),
    )
    ticket_id = db.Column(db.Integer, db.ForeignKey('helpdesk_tickets.id', ondelete='CASCADE'), primary_key=True)
    code = db.Column(db.String(16), nullable=False)
    catalog_revision = db.Column(db.Integer, nullable=False)
    schema_version = db.Column(db.Integer, nullable=False)
    title = db.Column(db.String(100), nullable=False)
