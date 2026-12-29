"""Stable queue ordering shared by the ticket list and Kanban."""
from flask import abort
from sqlalchemy import and_, case, or_

from models import Ticket
from templates.helpdesk.scope import OPEN, PRIORITIES, overdue_response
from templates.helpdesk.sla import overdue_resolution

SORTS = {
    'urgency': 'Срочность (SLA и приоритет)',
    'deadline': 'Ближайший незавершённый SLA',
    'oldest': 'Сначала старые заявки',
    'activity': 'Сначала последние обновления',
}


def sort_from(args):
    sort = args.get('sort', 'urgency')
    if len(args.getlist('sort')) > 1 or sort not in SORTS:
        abort(400)
    return sort


def next_deadline():
    """Only active, unfulfilled targets count; completed or untracked targets sort last."""
    active = Ticket.status.in_(OPEN)
    first_response = case((and_(active, Ticket.first_response_at.is_(None)),
                           Ticket.response_due_at), else_=None)
    resolution = case((active, Ticket.resolution_due_at), else_=None)
    return case(
        (and_(first_response.is_not(None),
              or_(resolution.is_(None), first_response <= resolution)), first_response),
        else_=resolution,
    )


def ordering(sort, now):
    priority = case({name: i for i, name in enumerate(PRIORITIES)},
                    value=Ticket.priority, else_=len(PRIORITIES))
    activity = (Ticket.updated_at.desc(), Ticket.id.desc())
    if sort == 'deadline':
        return (next_deadline().asc().nulls_last(), priority, *activity)
    if sort == 'oldest':
        return (Ticket.created_at.asc(), Ticket.id.asc())
    if sort == 'activity':
        return activity
    return (overdue_response(now).desc(), case((overdue_resolution(now), 1), else_=0).desc(),
            priority, *activity)
