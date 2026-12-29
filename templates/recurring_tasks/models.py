"""Persistent schedules and their immutable occurrence identities.

Keep the assignee link in the occurrence, not a string in the task description.
A removed Todo does not erase the occurrence identity or recreate old work.
"""
from datetime import datetime

from models import db


class RecurringTaskTemplate(db.Model):
    __tablename__ = 'recurring_task_templates'
    __table_args__ = (
        db.CheckConstraint("cadence IN ('daily','weekly','monthly')", name='ck_recurring_cadence'),
        db.CheckConstraint("kind IN ('maintenance','backup','license','other')", name='ck_recurring_kind'),
        db.CheckConstraint("priority IN ('низкий','средний','высокий','критичный')", name='ck_recurring_priority'),
        db.CheckConstraint('anchor_day BETWEEN 1 AND 31', name='ck_recurring_anchor'),
        db.CheckConstraint('due_days BETWEEN 0 AND 365', name='ck_recurring_due_days'),
        db.CheckConstraint('version >= 1', name='ck_recurring_version'),
        db.Index('ix_recurring_due_templates', 'enabled', 'next_run', 'id'),
    )

    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organizations.id', ondelete='RESTRICT'), nullable=False, index=True)
    title = db.Column(db.String(200), nullable=False)
    description = db.Column(db.Text, nullable=False, default='')
    kind = db.Column(db.String(20), nullable=False)
    priority = db.Column(db.String(50), nullable=False, default='средний')
    cadence = db.Column(db.String(10), nullable=False)
    anchor_day = db.Column(db.Integer, nullable=False)
    due_days = db.Column(db.Integer, nullable=False)
    next_run = db.Column(db.Date, nullable=False)
    enabled = db.Column(db.Boolean, nullable=False, default=True)
    escalation_enabled = db.Column(db.Boolean, nullable=False, default=True)
    creator_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'))
    assignee_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'))
    blocked_reason = db.Column(db.String(40))
    retry_after = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)
    version = db.Column(db.Integer, nullable=False, default=1)

    organization = db.relationship('Organization')
    creator = db.relationship('User', foreign_keys=[creator_id])
    assignee = db.relationship('User', foreign_keys=[assignee_id])


class RecurringTaskOccurrence(db.Model):
    __tablename__ = 'recurring_task_occurrences'
    __table_args__ = (
        db.UniqueConstraint('template_id', 'scheduled_on', name='uq_recurring_occurrence_date'),
        db.Index('ix_recurring_occurrence_escalation', 'escalated_at', 'escalation_enabled'),
        db.Index('ix_recurring_occurrence_org_date', 'organization_id', 'scheduled_on', 'id'),
    )

    id = db.Column(db.Integer, primary_key=True)
    template_id = db.Column(db.Integer, db.ForeignKey('recurring_task_templates.id', ondelete='RESTRICT'), nullable=False)
    organization_id = db.Column(db.Integer, db.ForeignKey('organizations.id', ondelete='RESTRICT'), nullable=False)
    scheduled_on = db.Column(db.Date, nullable=False)
    todo_id = db.Column(db.Integer, db.ForeignKey('todos.id', ondelete='SET NULL'), unique=True)
    assignee_id = db.Column(db.Integer, db.ForeignKey('users.id', ondelete='SET NULL'))
    escalation_enabled = db.Column(db.Boolean, nullable=False, default=True)
    escalated_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    template = db.relationship('RecurringTaskTemplate')
    todo = db.relationship('Todo')
    assignee = db.relationship('User')
