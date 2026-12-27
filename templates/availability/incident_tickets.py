"""Common ticket lifecycle for confirmed outages; no external notifications."""
from datetime import timedelta

from models import SITE_LINKS, Site, Ticket, TicketEvent, db
from templates.base.module_registry import is_module_enabled
from templates.helpdesk.scope import RESPONSE_MINUTES
from templates.helpdesk.sla import resolution_deadline
from templates.helpdesk.workflow import record_event


def unique_site(kind, resource_id, organization_id):
    if not is_module_enabled('sites'):
        return None
    links = SITE_LINKS[kind]
    rows = Site.query.join(links, links.c.site_id == Site.id).filter(
        links.c.resource_id == resource_id, Site.organization_id == organization_id,
        Site.archived.is_(False)).limit(2).all()
    return rows[0] if len(rows) == 1 else None


def create_ticket(organization_id, site, title, description, now, source):
    """Caller validates current authority and owns the incident row lock."""
    if not is_module_enabled('helpdesk'):
        return None
    ticket = Ticket(organization_id=organization_id, site=site, title=title[:200],
                    description=description, priority='high', created_at=now, updated_at=now,
                    response_due_at=now + timedelta(minutes=RESPONSE_MINUTES['high']),
                    resolution_due_at=resolution_deadline(now, 'high'))
    db.session.add(ticket)
    record_event(ticket, TicketEvent(source=source, changes='Автоматически создана заявка по подтверждённому наблюдению'))
    return ticket


def add_observation(ticket_id, organization_id, now, source, changes):
    if not ticket_id:
        return
    ticket = Ticket.query.filter_by(id=ticket_id, organization_id=organization_id).with_for_update().first()
    if ticket:
        ticket.updated_at = max(ticket.updated_at, now)
        record_event(ticket, TicketEvent(source=source, changes=changes),
                     notifications=is_module_enabled('helpdesk'))


def duration_text(start, end):
    minutes = max(0, int((end-start).total_seconds() // 60))
    days, minutes = divmod(minutes, 1440)
    hours, minutes = divmod(minutes, 60)
    if not (days or hours or minutes):
        return '< 1 мин'
    return (f'{days} д ' if days else '') + (f'{hours} ч ' if hours or days else '') + f'{minutes} мин'
