"""Organization-scoped Kanban. A move goes through the normal ticket workflow."""
import hmac
from datetime import UTC, datetime

from flask import (
    abort,
    current_app,
    jsonify,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import and_, case, func
from sqlalchemy.orm import joinedload

from models import Ticket, TicketEvent, db
from templates.auth.session_security import browser_csrf_token
from templates.base.requirements import get_current_user
from templates.helpdesk.scope import (
    OPEN,
    PRIORITIES,
    STATUSES,
    is_staff,
    overdue_response,
    search_tickets,
    unread_ids,
    visible_tickets,
)
from templates.helpdesk.sla import (
    RESOLUTION_LABELS,
    overdue_resolution,
    resolution_filters,
)
from templates.helpdesk.workflow import change_ticket, commit_event, transitions

PAGE_SIZE = 20


def queues(now):
    active = Ticket.status.in_(OPEN)
    choices = {
        'all': ('Все заявки', True),
        'done': ('Выполненные', Ticket.status.in_(('resolved', 'closed'))),
        'open': ('Открытые', active),
        'unread': ('Новые события', Ticket.id.in_(unread_ids())),
        'overdue': ('Просрочен первый ответ', overdue_response(now)),
        'resolution_overdue': ('Просрочено решение', overdue_resolution(now)),
    }
    if is_staff():
        choices.update(mine=('Назначены мне', and_(active, Ticket.assignee_id == get_current_user().id)),
                       free=('Без исполнителя', and_(active, Ticket.assignee_id.is_(None))))
    return choices


def filters_for(args, choices):
    """Only known query controls are propagated; never accept an arbitrary return URL."""
    view = args.get('view', 'all')
    priority = args.get('priority', '')
    status = args.get('status', '')
    sla = args.get('sla', '')
    if (view not in choices or (priority and priority not in PRIORITIES)
            or (status and status not in STATUSES) or (sla and sla not in RESOLUTION_LABELS)):
        abort(400)
    filters = {'view': view, 'q': args.get('q', '').strip()[:100], 'priority': priority, 'status': status, 'sla': sla}
    for key in ('site_id', 'device_id'):
        value = args.get(key)
        if value:
            if not value.isascii() or not value.isdigit() or len(value) > 10 or int(value) > 2147483647:
                abort(400)
            filters[key] = int(value)
    return filters


def render_board(site_from, device_from):
    now = datetime.now(UTC).replace(tzinfo=None)  # Match the existing naive UTC ticket timestamps.
    choices = queues(now)
    filters = filters_for(request.args, choices)
    # The existing list routes resolve sites/devices against both module rights and active organization.
    site = site_from(request.args.get('site_id'))
    device = device_from(request.args.get('device_id'))
    query = visible_tickets().filter(choices[filters['view']][1])
    if site:
        query = query.filter_by(site_id=site.id, organization_id=site.organization_id)
    if device:
        query = query.filter_by(device_id=device.id, organization_id=device.organization_id)
    if filters['q']:
        query = search_tickets(query, filters['q'])
    if filters['priority']:
        query = query.filter_by(priority=filters['priority'])
    if filters['status']:
        query = query.filter_by(status=filters['status'])
    if filters['sla']:
        query = query.filter(resolution_filters(now)[filters['sla']])
    counts = dict(query.with_entities(Ticket.status, func.count(Ticket.id)).group_by(Ticket.status).all())
    columns, rows = [], []
    # Each column has its own bounded page, so large closed histories do not slow down the active queue.
    priority_order = case({name: i for i, name in enumerate(PRIORITIES)}, value=Ticket.priority, else_=len(PRIORITIES))
    ordering = (overdue_response(now).desc(), overdue_resolution(now).desc().nulls_last(),
                priority_order, Ticket.updated_at.desc(), Ticket.id.desc())
    for key, label in STATUSES.items():
        total = counts.get(key, 0)
        pages = max(1, (total + PAGE_SIZE - 1) // PAGE_SIZE)
        page = max(1, min(pages, request.args.get('page_' + key, 1, type=int)))
        tickets = []
        if total:
            tickets = query.filter(Ticket.status == key).options(
                joinedload(Ticket.organization), joinedload(Ticket.assignee),
                joinedload(Ticket.site), joinedload(Ticket.device),
            ).order_by(*ordering).offset((page - 1) * PAGE_SIZE).limit(PAGE_SIZE).all()
        rows.extend(tickets)
        columns.append({'key': key, 'label': label, 'total': total, 'pages': pages, 'page': page, 'tickets': tickets})
    ids = [row.id for row in rows]
    versions, unread = {}, set()
    if ids:
        versions = dict(db.session.query(TicketEvent.ticket_id, func.max(TicketEvent.id)).filter(
            TicketEvent.ticket_id.in_(ids)).group_by(TicketEvent.ticket_id).all())
        unread = set(db.session.scalars(unread_ids().where(TicketEvent.ticket_id.in_(ids))))
    moves = {ticket.id: transitions(ticket) for ticket in rows if ticket.id in versions}
    pages = {'page_' + c['key']: c['page'] for c in columns if c['page'] > 1}
    for column in columns:
        name = 'page_' + column['key']
        if column['page'] > 1:
            column['prev_url'] = url_for('helpdesk.board', **{**filters, **pages, name: column['page'] - 1}, _anchor='kanban-' + column['key'])
        if column['page'] < column['pages']:
            column['next_url'] = url_for('helpdesk.board', **{**filters, **pages, name: column['page'] + 1}, _anchor='kanban-' + column['key'])
    response = current_app.make_response(render_template(
        'helpdesk/board.html', columns=columns, total=sum(counts.values()), versions=versions,
        allowed_moves=moves, unread=unread, board_views=choices, filters=filters, site=site, device=device,
        csrf=browser_csrf_token(), board_pages=pages,
    ))
    response.cache_control.no_store = True
    return response


def move_ticket(ticket_id):
    """Apply an explicit, confirmed move using the very same locked workflow as detail()."""
    choices = queues(datetime.now(UTC).replace(tzinfo=None))
    filters = filters_for(request.args, choices)
    allowed = {'csrf_token', 'version', 'status', 'comment', 'resolution'}
    if set(request.form) - allowed or any(len(request.form.getlist(key)) != 1 for key in request.form) or request.files:
        abort(400)
    token = request.form.get('csrf_token', '')
    expected = session.get('browser_csrf_token', '')
    if not token or not expected or not token.isascii() or not hmac.compare_digest(token, expected):
        abort(403)
    ticket = visible_tickets().filter_by(id=ticket_id).with_for_update().first_or_404()
    latest = db.session.scalar(db.select(func.max(TicketEvent.id)).where(TicketEvent.ticket_id == ticket.id))
    if latest is None or request.form.get('version') != str(latest):
        db.session.rollback()
        return jsonify(error='Заявка уже изменилась. Обновите доску и проверьте историю.'), 409
    target = request.form.get('status')
    if target not in transitions(ticket):
        db.session.rollback()
        abort(403, description='Этот переход недоступен для текущего статуса и роли.')
    try:
        commit_event(ticket, change_ticket(ticket))
    except ValueError as exc:
        db.session.rollback()
        return jsonify(error=str(exc)), 400
    # No URL from the form is ever followed. The completed action is recorded before returning.
    return jsonify(success=True, redirect=url_for('helpdesk.board', **filters))
