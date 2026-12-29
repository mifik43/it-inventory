from datetime import datetime, timedelta

from flask import abort, request
from sqlalchemy import select

from models import Ticket, TicketEvent, TicketNotification, User, db
from templates.base.requirements import get_current_user
from templates.helpdesk.files import save_files
from templates.helpdesk.scope import (
    OPEN,
    PRIORITIES,
    RESPONSE_MINUTES,
    STATUSES,
    is_staff,
    staff_for,
)
from templates.helpdesk.sla import resolution_deadline


def field(name, limit=10000):
    value = request.form.get(name, '').strip()
    if len(value) > limit or '\x00' in value:
        raise ValueError('Проверьте длину и формат введённого текста.')
    return value


def new_ticket(org, site, device, requester=None, *, structured=None):
    title, description = structured if structured is not None else (field('title', 200), field('description'))
    priority = field('priority') or 'normal'
    if not title or not description or priority not in PRIORITIES:
        raise ValueError('Укажите тему, описание и приоритет.')
    now = datetime.utcnow()  # noqa: DTZ003 - preserve naive UTC clock
    ticket = Ticket(organization=org, requester_id=requester.id if requester else get_current_user().id, site=site, device=device,
                    contact=field('contact', 200), title=title, description=description,
                    created_at=now, updated_at=now, priority=priority,
                    response_due_at=now + timedelta(minutes=RESPONSE_MINUTES[priority]),
                    resolution_due_at=resolution_deadline(now, priority))
    db.session.add(ticket)
    return ticket, TicketEvent(changes='Заявка создана')


def transitions(ticket):
    if ticket.status == 'resolved':
        return ['in_progress', 'closed']
    if ticket.status == 'closed':
        return ['in_progress'] if is_staff() else []
    if is_staff():
        return [s for s in ('in_progress', 'waiting', 'resolved') if s != ticket.status]
    return []


def change_ticket(ticket):
    form = request.form
    staff = is_staff()
    if not staff and any(key in form for key in ('assignee_id', 'minutes', 'resolution', 'priority')):
        abort(403)
    status = form.get('status') or ticket.status
    if status != ticket.status and status not in transitions(ticket):
        abort(403)
    if ticket.status == status == 'closed':
        abort(409)
    now = datetime.utcnow()  # noqa: DTZ003 - preserve naive UTC clock
    changes = []
    comment, solution = field('comment'), field('resolution')
    minutes = field('minutes', 4) or '0'
    if not minutes.isascii() or not minutes.isdigit() or int(minutes) > 1440:
        raise ValueError('Укажите от 0 до 1440 минут.')
    event = TicketEvent(comment=comment, minutes=int(minutes))
    if 'assignee_id' in form:
        value = form['assignee_id']
        if value != str(ticket.assignee_id or ''):
            person = None
            if value:
                if not value.isascii() or not value.isdigit() or len(value) > 10:
                    abort(400)
                person = staff_for(ticket.organization).filter_by(id=int(value)).first_or_404()
            ticket.assignee_id = person.id if person else None
            changes.append(f'Исполнитель — {person.display_name}' if person else 'Исполнитель снят')
    priority = form.get('priority', ticket.priority)
    if priority != ticket.priority:
        if priority not in PRIORITIES or ticket.status not in OPEN:
            abort(400)
        ticket.priority = priority
        if not ticket.first_response_at:
            ticket.response_due_at = ticket.created_at + timedelta(minutes=RESPONSE_MINUTES[priority])
        changes.append('Приоритет — ' + PRIORITIES[priority])
        # Do not silently assign a retrospective SLA to legacy tickets. A
        # reprioritization of a tracked ticket changes its budget, not its start.
        if ticket.resolution_due_at is not None:
            previous_due = ticket.resolution_due_at
            ticket.resolution_due_at = resolution_deadline(ticket.created_at, priority)
            if previous_due != ticket.resolution_due_at:
                moscow = timedelta(hours=3)
                changes.append('Срок решения (МСК) — '
                               f'{previous_due + moscow:%d.%m.%Y %H:%M} → '
                               f'{ticket.resolution_due_at + moscow:%d.%m.%Y %H:%M}')

    if solution and (status != 'resolved' or ticket.status == 'resolved'):
        raise ValueError('Для сохранения решения выберите статус «Решена».')
    if ticket.status == status == 'waiting' and comment and ticket.requester_id == get_current_user().id:
        status = 'in_progress'
    if status != ticket.status:
        if status == 'resolved':
            if not solution:
                raise ValueError('Опишите решение заявки.')
            ticket.resolution = event.resolution = solution
            ticket.resolved_at = now
        elif status == 'closed':
            ticket.closed_at = now
        elif ticket.status in ('closed', 'resolved'):
            if not comment:
                raise ValueError('Укажите в комментарии причину возврата в работу.')
            ticket.resolved_at = ticket.closed_at = ticket.resolution = None
        elif status == 'waiting' and not comment:
            raise ValueError('Напишите, что нужно уточнить у заявителя.')
        changes.append(f'{STATUSES[ticket.status]} → {STATUSES[status]}')
        ticket.status = status

    reply = comment and ticket.requester_id != get_current_user().id
    if staff and (reply or solution) and not ticket.first_response_at:
        ticket.first_response_at = now
        changes.append('Первый ответ поддержки')
    ticket.spent_minutes += event.minutes
    ticket.updated_at = now
    event.changes = '\n'.join(changes)
    return event


def mark_read(ticket, through_id):
    events = select(TicketEvent.id).where(TicketEvent.ticket_id == ticket.id, TicketEvent.id <= through_id)
    TicketNotification.query.filter(
        TicketNotification.user_id == get_current_user().id, TicketNotification.event_id.in_(events),
        TicketNotification.read_at.is_(None),
    ).update({'read_at': datetime.utcnow()}, synchronize_session=False)  # noqa: DTZ003


def record_event(ticket, event, *, notify_staff=False, notifications=True):
    """Persist the event and notifications in the caller's transaction."""
    db.session.flush()
    event.ticket_id = ticket.id
    event.created_at = ticket.updated_at
    db.session.add(event)
    db.session.flush()
    if not notifications:
        return
    staff_ids = {row.id for row in staff_for(ticket.organization).with_entities(User.id)}
    recipients = staff_ids if notify_staff or ticket.assignee_id not in staff_ids else {ticket.assignee_id}
    if ticket.requester_id:
        recipients.add(ticket.requester_id)
    for uid in recipients - {event.author_id}:
        db.session.add(TicketNotification(user_id=uid, event_id=event.id))


def commit_event(ticket, event):
    created_paths = []
    try:
        save_files(event, created_paths)
        if not (event.changes or event.comment or event.minutes or event.attachments):
            raise ValueError('Добавьте комментарий, файл или изменение заявки.')
        event.author_id = get_current_user().id
        record_event(ticket, event)
        mark_read(ticket, event.id)
        db.session.commit()
    except Exception:
        db.session.rollback()
        for path in created_paths:
            path.unlink(missing_ok=True)
        raise
