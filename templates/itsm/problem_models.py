"""Problem records contain authored technical findings, not ticket conversations."""
from models import db


class Problem(db.Model):
    __tablename__ = 'itsm_problems'
    __table_args__ = (
        db.Index('ix_itsm_problem_queue', 'organization_id', 'status', 'updated_at'),
        db.CheckConstraint("status IN ('investigating','known_error','resolved')", name='ck_itsm_problem_status'),
        db.CheckConstraint('version >= 1', name='ck_itsm_problem_version'),
        db.CheckConstraint("(status = 'resolved' AND verified_by IS NOT NULL AND verified_at IS NOT NULL AND verified_incident_count IS NOT NULL AND verified_incident_count >= 1) OR "
                           "(status <> 'resolved' AND verified_by IS NULL AND verified_at IS NULL AND verified_incident_count IS NULL)",
                           name='ck_itsm_problem_verification'),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organizations.id'), nullable=False)
    title = db.Column(db.String(160), nullable=False)
    cause = db.Column(db.Text, nullable=False, default='', server_default='')
    workaround = db.Column(db.Text, nullable=False, default='', server_default='')
    prevention = db.Column(db.Text, nullable=False, default='', server_default='')
    status = db.Column(db.String(16), nullable=False, default='investigating', server_default='investigating')
    version = db.Column(db.Integer, nullable=False, default=1, server_default='1')
    created_by = db.Column(db.Integer, nullable=False)
    updated_by = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False)
    verified_incident_count = db.Column(db.Integer)
    verified_by = db.Column(db.Integer)
    verified_at = db.Column(db.DateTime)


class ProblemIncident(db.Model):
    __tablename__ = 'itsm_problem_incidents'
    __table_args__ = (db.Index('ix_itsm_problem_incident_problem', 'problem_id'),)
    id = db.Column(db.Integer, primary_key=True)
    problem_id = db.Column(db.Integer, db.ForeignKey('itsm_problems.id', ondelete='CASCADE'), nullable=False)
    ticket_id = db.Column(db.Integer, db.ForeignKey('helpdesk_tickets.id', ondelete='CASCADE'), nullable=False, unique=True)
    linked_by = db.Column(db.Integer, nullable=False)
    linked_at = db.Column(db.DateTime, nullable=False)
    verified_closed_at = db.Column(db.DateTime)
