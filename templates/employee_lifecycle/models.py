"""Additive, checklist-only employee lifecycle records. Never mutate a User from this module."""
from datetime import UTC, datetime

from models import db


def utcnow():
    return datetime.now(UTC).replace(tzinfo=None)


class EmployeeLifecycle(db.Model):
    __tablename__ = 'employee_lifecycles'
    __table_args__ = (
        db.CheckConstraint("kind IN ('admission','transfer','offboarding')", name='ck_employee_lifecycle_kind'),
        db.CheckConstraint("state IN ('active','completed','cancelled')", name='ck_employee_lifecycle_state'),
        db.CheckConstraint("(kind = 'transfer' AND destination_org_id IS NOT NULL AND destination_org_id <> organization_id) OR (kind <> 'transfer' AND destination_org_id IS NULL)", name='ck_employee_lifecycle_destination'),
        db.CheckConstraint('version >= 1', name='ck_employee_lifecycle_version'),
        db.CheckConstraint("(state = 'active' AND closed_at IS NULL) OR (state <> 'active' AND closed_at IS NOT NULL)", name='ck_employee_lifecycle_closed'),
        db.Index('uq_employee_lifecycle_active_employee', 'employee_id', unique=True,
                 postgresql_where=db.text("state = 'active'"), sqlite_where=db.text("state = 'active'")),
        db.Index('ix_employee_lifecycle_source_state', 'organization_id', 'state', 'id'),
        db.Index('ix_employee_lifecycle_destination_state', 'destination_org_id', 'state', 'id'),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organizations.id', ondelete='RESTRICT'), nullable=False)
    destination_org_id = db.Column(db.Integer, db.ForeignKey('organizations.id', ondelete='RESTRICT'))
    employee_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='RESTRICT'), nullable=False)
    employee_name = db.Column(db.String(200), nullable=False)
    assignee_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='RESTRICT'), nullable=False)
    assignee_name = db.Column(db.String(200), nullable=False)
    kind = db.Column(db.String(16), nullable=False)
    state = db.Column(db.String(12), nullable=False, default='active')
    version = db.Column(db.Integer, nullable=False, default=1)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
    closed_at = db.Column(db.DateTime)
    organization = db.relationship('Organization', foreign_keys=[organization_id])
    destination = db.relationship('Organization', foreign_keys=[destination_org_id])
    steps = db.relationship('EmployeeLifecycleStep', order_by='EmployeeLifecycleStep.position', lazy='selectin')
    events = db.relationship('EmployeeLifecycleEvent', order_by='EmployeeLifecycleEvent.id', lazy='selectin')


class EmployeeLifecycleStep(db.Model):
    __tablename__ = 'employee_lifecycle_steps'
    __table_args__ = (
        db.UniqueConstraint('case_id', 'position', name='uq_employee_lifecycle_step_position'),
        db.CheckConstraint('position BETWEEN 1 AND 12', name='ck_employee_lifecycle_step_position'),
        db.CheckConstraint("state IN ('pending','confirmed')", name='ck_employee_lifecycle_step_state'),
        db.CheckConstraint("(state = 'pending' AND confirmed_at IS NULL AND actor_id IS NULL AND actor_name IS NULL AND evidence_no IS NULL AND evidence_kind IS NULL) OR (state = 'confirmed' AND confirmed_at IS NOT NULL AND actor_id IS NOT NULL AND actor_name IS NOT NULL)", name='ck_employee_lifecycle_step_confirmation'),
        db.CheckConstraint("(evidence_kind IS NULL AND evidence_no IS NULL) OR (evidence_kind IS NOT NULL AND evidence_no IS NOT NULL AND evidence_kind IN ('act','warehouse') AND evidence_no > 0)", name='ck_employee_lifecycle_step_evidence'),
    )
    case_id = db.Column(db.Integer, db.ForeignKey('employee_lifecycles.id', ondelete='RESTRICT'), primary_key=True)
    code = db.Column(db.String(32), primary_key=True)
    position = db.Column(db.Integer, nullable=False)
    state = db.Column(db.String(12), nullable=False, default='pending')
    confirmed_at = db.Column(db.DateTime)
    actor_id = db.Column(db.Integer)
    actor_name = db.Column(db.String(100))
    evidence_no = db.Column(db.BigInteger)
    evidence_kind = db.Column(db.String(12))


class EmployeeLifecycleEvent(db.Model):
    __tablename__ = 'employee_lifecycle_events'
    __table_args__ = (
        db.CheckConstraint("action IN ('create','confirm','reassign','complete','cancel')", name='ck_employee_lifecycle_event_action'),
        db.Index('ix_employee_lifecycle_event_case', 'case_id', 'id'),
    )
    id = db.Column(db.Integer, primary_key=True)
    case_id = db.Column(db.Integer, db.ForeignKey('employee_lifecycles.id', ondelete='RESTRICT'), nullable=False)
    actor_id = db.Column(db.Integer, nullable=False)
    actor_name = db.Column(db.String(100), nullable=False)
    action = db.Column(db.String(12), nullable=False)
    step_code = db.Column(db.String(32))
    assignee_id = db.Column(db.Integer)
    created_at = db.Column(db.DateTime, nullable=False, default=utcnow)
