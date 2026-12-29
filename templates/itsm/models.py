"""A manually written, independently reviewable HelpDesk solution."""
from models import db


class HelpdeskSolution(db.Model):
    __tablename__ = 'itsm_helpdesk_solutions'
    __table_args__ = (
        db.Index('ix_itsm_solution_org_status', 'organization_id', 'status', 'updated_at'),
        db.CheckConstraint("status IN ('draft', 'published', 'retired')", name='ck_itsm_solution_status'),
        db.CheckConstraint('version >= 1', name='ck_itsm_solution_version'),
        db.CheckConstraint('approved_by IS NULL OR approved_by <> created_by', name='ck_itsm_solution_independent'),
        db.CheckConstraint(
            "(status = 'published' AND approved_by IS NOT NULL AND approved_at IS NOT NULL "
            "AND verified_closed_at IS NOT NULL) OR "
            "(status <> 'published' AND approved_by IS NULL AND approved_at IS NULL "
            "AND verified_closed_at IS NULL)", name='ck_itsm_solution_approval'),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organizations.id'), nullable=False)
    source_ticket_id = db.Column(db.Integer, db.ForeignKey('helpdesk_tickets.id', ondelete='CASCADE'),
                                 nullable=False, unique=True)
    title = db.Column(db.String(160), nullable=False)
    keywords = db.Column(db.String(240), nullable=False)
    solution = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(12), nullable=False, default='draft', server_default='draft')
    version = db.Column(db.Integer, nullable=False, default=1, server_default='1')
    created_by = db.Column(db.Integer, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False)
    updated_by = db.Column(db.Integer, nullable=False)
    updated_at = db.Column(db.DateTime, nullable=False)
    approved_by = db.Column(db.Integer)
    approved_at = db.Column(db.DateTime)
    # A reassignment/reopening/closure is never treated as approval of old evidence.
    verified_closed_at = db.Column(db.DateTime)


class HelpdeskSolutionReuse(db.Model):
    __tablename__ = 'itsm_helpdesk_solution_reuses'
    __table_args__ = (
        db.Index('ix_itsm_reuse_org_solution', 'organization_id', 'solution_id'),
        db.CheckConstraint('solution_version >= 1', name='ck_itsm_reuse_version'),
    )
    id = db.Column(db.Integer, primary_key=True)
    organization_id = db.Column(db.Integer, db.ForeignKey('organizations.id'), nullable=False)
    ticket_id = db.Column(db.Integer, db.ForeignKey('helpdesk_tickets.id', ondelete='CASCADE'),
                          nullable=False, unique=True)
    solution_id = db.Column(db.Integer, db.ForeignKey('itsm_helpdesk_solutions.id', ondelete='CASCADE'), nullable=False)
    solution_version = db.Column(db.Integer, nullable=False)
    verified_closed_at = db.Column(db.DateTime, nullable=False)
    linked_by = db.Column(db.Integer, nullable=False)
    linked_at = db.Column(db.DateTime, nullable=False)
