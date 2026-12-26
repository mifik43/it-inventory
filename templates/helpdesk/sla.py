"""Resolution SLA. Deadlines are naive UTC just like the existing response SLA."""
from datetime import timedelta

from sqlalchemy import and_, or_

from models import Ticket
from templates.helpdesk.scope import OPEN

RESOLUTION_HOURS = {'critical': 4, 'high': 8, 'normal': 24, 'low': 72}
COMPLETE = ('resolved', 'closed')
RESOLUTION_LABELS = {
    'pending': 'В пределах срока',
    'overdue': 'Решение просрочено',
    'on_time': 'Решена вовремя',
    'late': 'Решена с опозданием',
    'untracked': 'Срок решения не назначен',
}


def resolution_deadline(created_at, priority):
    """Clock runs from original creation, without pausing in waiting status."""
    return created_at + timedelta(hours=RESOLUTION_HOURS[priority])


def overdue_resolution(now):
    return and_(Ticket.status.in_(OPEN), Ticket.resolution_due_at < now)


def resolution_filters(now):
    """Use the same boundaries as resolution_state for SQL list/statistics queries."""
    completed = and_(Ticket.status.in_(COMPLETE), Ticket.resolved_at.is_not(None),
                     Ticket.resolution_due_at.is_not(None))
    return {
        'pending': and_(Ticket.status.in_(OPEN), Ticket.resolution_due_at >= now),
        'overdue': overdue_resolution(now),
        'on_time': and_(completed, Ticket.resolved_at <= Ticket.resolution_due_at),
        'late': and_(completed, Ticket.resolved_at > Ticket.resolution_due_at),
        'untracked': or_(Ticket.resolution_due_at.is_(None),
                         and_(Ticket.status.in_(COMPLETE), Ticket.resolved_at.is_(None))),
    }


def resolution_state(ticket, now):
    if ticket.resolution_due_at is None:
        return 'untracked'
    if ticket.status in OPEN:
        return 'overdue' if ticket.resolution_due_at < now else 'pending'
    if ticket.status in COMPLETE and ticket.resolved_at is not None:
        return 'late' if ticket.resolved_at > ticket.resolution_due_at else 'on_time'
    return 'untracked'
