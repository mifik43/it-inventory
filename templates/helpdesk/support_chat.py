"""Support dialogs backed by ticket events, not duplicate general-chat records."""
import hmac
from datetime import UTC, datetime
from uuid import UUID, uuid4

from flask import (
    abort,
    flash,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import and_, case, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload

from models import Ticket, TicketEvent, db
from templates.auth.session_security import browser_csrf_token
from templates.base.requirements import get_current_user
from templates.helpdesk.files import same_uploaded_files
from templates.helpdesk.scope import (
    OPEN,
    STATUSES,
    is_staff,
    search_tickets,
    staff_for,
    unread_ids,
    visible_tickets,
)
from templates.helpdesk.workflow import change_ticket, commit_event, mark_read

PAGE_SIZE = 30
MESSAGE_LIMIT = 100


def filters():
    staff = is_staff()
    choices = {'all': 'Все активные', 'unread': 'Непрочитанные'}
    if staff:
        choices.update(free='Свободные', mine='Мои', other='У коллег')
    view = request.args.get('view', 'all')
    if view not in choices:
        abort(400)
    return choices, view, request.args.get('q', '').strip()[:100], max(1, min(1000000, request.args.get('page', 1, type=int)))


def queue(selected=None):
    choices, view, term, page_num = filters()
    user_id = get_current_user().id
    base = visible_tickets().filter(Ticket.status.in_(OPEN))
    if term:
        base = search_tickets(base, term)
    conditions = {'all': True, 'unread': Ticket.id.in_(unread_ids()), 'free': Ticket.assignee_id.is_(None),
                  'mine': Ticket.assignee_id == user_id,
                  'other': and_(Ticket.assignee_id.is_not(None), Ticket.assignee_id != user_id)}
    counts = {key: base.filter(conditions[key]).count() for key in choices}
    page = base.filter(conditions[view]).options(joinedload(Ticket.organization), joinedload(Ticket.assignee),
                                               joinedload(Ticket.requester)).order_by(
        case((Ticket.id.in_(unread_ids()), 0), else_=1), Ticket.updated_at.desc(), Ticket.id.desc()).paginate(
        page=page_num, per_page=PAGE_SIZE, error_out=False)
    ids = [row.id for row in page.items]
    unread = set(db.session.scalars(unread_ids().where(TicketEvent.ticket_id.in_(ids)))) if ids else set()
    return {'chat_views': choices, 'chat_view': view, 'chat_q': term, 'chat_page': page, 'chat_counts': counts,
            'chat_unread': unread, 'selected_id': selected}


def controls(ticket):
    user = get_current_user()
    staff = is_staff()
    active = ticket.status in OPEN
    own = ticket.requester_id == user.id
    assigned = ticket.assignee_id == user.id
    return {'active': active, 'can_claim': staff and active and (not ticket.assignee_id or assigned and ticket.status == 'new'),
            'can_send': active and (own or staff and assigned), 'can_resolve': active and staff and assigned,
            'can_confirm': ticket.status == 'resolved' and (own or staff and assigned)}


def ticket_context(ticket, client_version=None):
    latest = db.session.scalar(db.select(func.max(TicketEvent.id)).where(TicketEvent.ticket_id == ticket.id)) or 0
    events, older = [], False
    if client_version != str(latest):
        events = TicketEvent.query.filter_by(ticket_id=ticket.id).options(joinedload(TicketEvent.author),
            selectinload(TicketEvent.attachments)).order_by(TicketEvent.id.desc()).limit(MESSAGE_LIMIT + 1).all()
        older = len(events) > MESSAGE_LIMIT
        events = list(reversed(events[:MESSAGE_LIMIT]))
    unread = db.session.scalar(unread_ids().where(TicketEvent.ticket_id == ticket.id)) is not None
    return {'ticket': ticket, 'events': events, 'older': older, 'version': latest, 'has_unread': unread,
            'chat_token': browser_csrf_token(), 'chat_key': str(uuid4()), **controls(ticket)}


def private(response):
    response.cache_control.no_store = True
    return response


def render_chat(ticket_id=None, *, status_code=200):
    ctx = queue(ticket_id)
    if ticket_id:
        ticket = visible_tickets().filter_by(id=ticket_id).first_or_404()
    else:
        ticket = ctx['chat_page'].items[0] if ctx['chat_page'].items else None
        ctx['selected_id'] = ticket.id if ticket else None
    details = ticket_context(ticket) if ticket else {'ticket': None, 'chat_token': browser_csrf_token()}
    return private(make_response(render_template('helpdesk/support_chat.html', **ctx, **details), status_code))


def chat_feed():
    raw = request.args.get('ticket_id', '')
    ticket = None
    if raw:
        if not raw.isascii() or not raw.isdigit() or len(raw) > 10 or int(raw) > 2147483647:
            abort(400)
        ticket = visible_tickets().filter_by(id=int(raw)).first_or_404()
    ctx = queue(ticket.id if ticket else None)
    result = {'queue': render_template('helpdesk/support_queue.html', **ctx)}
    if ticket:
        details = ticket_context(ticket, request.args.get('version'))
        result.update(status=render_template('helpdesk/support_status.html', **details),
                      version=details['version'], unread=details['has_unread'], **controls(ticket))
        if request.args.get('version') != str(details['version']):
            result['messages'] = render_template('helpdesk/support_messages.html', **details)
    return private(jsonify(result))


def check_form(allowed, files=False):
    token = request.form.get('csrf_token', '')
    if not token or not token.isascii() or not hmac.compare_digest(token, session.get('browser_csrf_token', '')):
        abort(403)
    if set(request.form) - set(allowed) - {'csrf_token', 'action'} or any(len(request.form.getlist(k)) != 1 for k in request.form):
        abort(400)
    if set(request.files) - ({'attachments'} if files else set()):
        abort(400)


def target(ticket_id=None, *, completed=False):
    _, view, term, page = filters()
    args = {'view': view, 'q': term, 'page': page}
    if completed:
        args['completed'] = ticket_id
    elif ticket_id:
        args['ticket_id'] = ticket_id
    return url_for('helpdesk.chats', **args)


def answer(ticket_id, message, status, *, completed=False):
    if request.accept_mimetypes.best == 'application/json':
        return private(jsonify({'message': message, 'redirect': target(ticket_id, completed=completed)} if status < 400
                               else {'error': message})), status if status >= 400 else 200
    flash(message, 'success' if status < 400 else 'warning')
    if status >= 400:
        return render_chat(ticket_id, status_code=status)
    return redirect(target(ticket_id, completed=completed), 303)


def perform_action(ticket_id):
    action = request.form.get('action')
    fields = {'claim': set(), 'send': {'comment', 'key'}, 'resolve': {'status', 'resolution', 'version'},
              'confirm': {'status', 'version'}, 'read': {'version'}}
    if action not in fields:
        abort(400)
    check_form(fields[action], files=action == 'send')
    # Ticket row serializes all writers with the board and ordinary ticket detail.
    ticket = visible_tickets().filter_by(id=ticket_id).with_for_update().first_or_404()
    user = get_current_user()
    flags = controls(ticket)
    latest = db.session.scalar(db.select(func.max(TicketEvent.id)).where(TicketEvent.ticket_id == ticket.id)) or 0
    if action == 'read':
        through = request.form.get('version', '')
        if not through.isascii() or not through.isdigit() or len(through) > 10 or int(through) > 2147483647:
            abort(400)
        TicketEvent.query.filter_by(ticket_id=ticket.id, id=int(through)).first_or_404()
        mark_read(ticket, int(through))
        db.session.commit()
        return '', 204
    if action == 'claim':
        if not is_staff():
            abort(403)
        if ticket.assignee_id == user.id and ticket.status in ('in_progress', 'waiting'):
            return answer(ticket_id, 'Заявка уже принята вами.', 303)
        if not flags['can_claim'] or not staff_for(ticket.organization).filter_by(id=user.id).first():
            db.session.rollback()
            return answer(ticket_id, 'Заявку уже взял другой администратор или она завершена.', 409)
        old = ticket.status
        ticket.assignee_id = user.id
        ticket.status = 'in_progress'
        ticket.updated_at = datetime.now(UTC).replace(tzinfo=None)
        event = TicketEvent(changes=f'Заявка принята в работу\nИсполнитель — {user.display_name}\n{STATUSES[old]} → В работе')
        commit_event(ticket, event)
        return answer(ticket_id, 'Заявка принята в работу.', 303)
    if action == 'send':
        try:
            key = str(UUID(request.form.get('key', '')))
        except ValueError:
            abort(400)
        existing = TicketEvent.query.filter_by(chat_request_key=key).first()
        if existing:
            if (existing.ticket_id != ticket.id or existing.author_id != user.id
                    or existing.changes == 'Заявка создана'
                    or existing.comment != request.form.get('comment', '').strip()):
                abort(409)
            if not same_uploaded_files(existing):
                db.session.rollback()
                return answer(ticket_id, 'Вложения отличаются от сохранённого сообщения или оригинал недоступен. '
                              'Проверьте переписку; для нового сообщения прикрепите нужные файлы заново.', 409)
            return answer(ticket_id, 'Сообщение уже отправлено.', 303)
        if not flags['can_send']:
            db.session.rollback()
            return answer(ticket_id, 'Диалог завершён или назначен другому исполнителю.', 409)
        try:
            event = change_ticket(ticket)
            event.chat_request_key = key
            commit_event(ticket, event)
        except ValueError as exc:
            db.session.rollback()
            return answer(ticket_id, str(exc), 400)
        except IntegrityError:
            db.session.rollback()
            return answer(ticket_id, 'Сообщение уже отправлено или форма устарела. Обновите диалог.', 409)
        return answer(ticket_id, 'Сообщение отправлено.', 303)
    allowed = flags['can_resolve'] if action == 'resolve' else flags['can_confirm']
    expected_status = 'resolved' if action == 'resolve' else 'closed'
    if not allowed:
        abort(403)
    if request.form.get('status') != expected_status:
        abort(400)
    if request.form.get('version') != str(latest):
        db.session.rollback()
        return answer(ticket_id, 'Появилось новое событие. Проверьте переписку и повторите действие.', 409)
    try:
        commit_event(ticket, change_ticket(ticket))
    except ValueError as exc:
        db.session.rollback()
        return answer(ticket_id, str(exc), 400)
    return answer(ticket_id, 'Диалог завершён. Заявка в выполненных, переписка сохранена.', 303, completed=True)
