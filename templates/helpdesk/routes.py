import hmac
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from flask import (
    Blueprint,
    abort,
    flash,
    redirect,
    render_template,
    request,
    send_from_directory,
    session,
    url_for,
)
from sqlalchemy import and_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload, selectinload
from werkzeug.exceptions import Forbidden

from models import SITE_LINKS, Device, Site, Ticket, TicketAttachment, TicketEvent, db
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.helpdesk.applicant import applicant_only
from templates.helpdesk.files import directory
from templates.helpdesk.scope import (
    OPEN,
    PRIORITIES,
    RESPONSE_MINUTES,
    STATUSES,
    can_access,
    is_staff,
    overdue_response,
    requesters_for,
    search_tickets,
    staff_for,
    unread_ids,
    visible_tickets,
)
from templates.helpdesk.sla import (
    RESOLUTION_HOURS,
    RESOLUTION_LABELS,
    overdue_resolution,
    resolution_filters,
    resolution_state,
)
from templates.helpdesk.workflow import (
    change_ticket,
    commit_event,
    mark_read,
    new_ticket,
    transitions,
)
from templates.roles.permissions import Permissions as P

helpdesk_bp = Blueprint('helpdesk', __name__, url_prefix='/helpdesk')


@helpdesk_bp.before_request
def check_access():
    if not can_access():
        abort(403)


@helpdesk_bp.app_context_processor
def notification_badge():
    if not can_access():
        return {}
    try:
        count = visible_tickets().filter(Ticket.id.in_(unread_ids())).count()
    except Forbidden:
        # A stale organization selection must not break the switcher or error pages.
        return {}
    return {'unread_tickets': count}


def can_link(module, permission):
    return permission in get_current_user_permissions() and is_module_enabled(module)


@helpdesk_bp.context_processor
def labels():
    return {'statuses': STATUSES, 'priorities': PRIORITIES, 'response_minutes': RESPONSE_MINUTES,
                'resolution_hours': RESOLUTION_HOURS, 'resolution_labels': RESOLUTION_LABELS, 'resolution_state': resolution_state,
                'staff': is_staff(), 'actor': get_current_user(), 'now': datetime.utcnow(), 'active_statuses': OPEN,  # noqa: DTZ003 - legacy naive UTC clock
                'show_sites': can_link('sites', P.sites_read), 'show_devices': can_link('devices', P.devices_read),
                'moscow': lambda t: (t + timedelta(hours=3)).strftime('%d.%m.%Y %H:%M')}


def record_id(value):
    if not value.isascii() or not value.isdigit() or len(value) > 10:
        abort(400)
    return int(value)


def site_from(value, org=None):
    if not value:
        return None
    if not can_link('sites', P.sites_read):
        abort(403)
    orgs = [org] if org else selected_organization_scope()[0]
    site = Site.query.filter(Site.id == record_id(value), Site.organization_id.in_([o.id for o in orgs])).first_or_404()
    if org and site.archived:
        abort(409)
    return site


def device_from(value, org=None):
    if not value:
        return None
    if not can_link('devices', P.devices_read):
        abort(403)
    orgs = [org] if org else selected_organization_scope()[0]
    return Device.query.filter(Device.id == record_id(value),
                               Device.organization_id.in_([o.id for o in orgs])).first_or_404()


@helpdesk_bp.get('/portal')
def portal():
    if is_staff():
        return redirect(url_for('helpdesk.chats'))
    query = visible_tickets()
    counts = {
        'active': query.filter(Ticket.status.in_(OPEN)).count(),
        'unread': query.filter(Ticket.id.in_(unread_ids())).count(),
        'done': query.filter(Ticket.status.in_(('resolved', 'closed'))).count(),
    }
    recent = query.options(joinedload(Ticket.assignee)).order_by(
        Ticket.updated_at.desc(), Ticket.id.desc()).limit(5).all()
    return render_template('helpdesk/portal.html', counts=counts, recent=recent)


@helpdesk_bp.get('/')
def index():
    args = request.args
    term = args.get('q', '').strip()[:100]
    view = args.get('view', 'open')
    priority = args.get('priority', '')
    status = args.get('status', '')
    sla = args.get('sla', '')
    site = site_from(args.get('site_id'))
    device = device_from(args.get('device_id'))
    query = visible_tickets()
    if site:
        query = query.filter_by(site_id=site.id, organization_id=site.organization_id)
    if device:
        query = query.filter_by(device_id=device.id, organization_id=device.organization_id)
    active = Ticket.status.in_(OPEN)
    now = datetime.utcnow()  # noqa: DTZ003 - preserve naive UTC clock
    overdue = overdue_response(now)
    resolution_overdue = overdue_resolution(now)
    sla_filters = resolution_filters(now)
    views = {
        'open': ('Открытые', active),
        'unread': ('Новые события', Ticket.id.in_(unread_ids())),
        'overdue': ('Просрочен ответ', overdue),
        'resolution_overdue': ('Просрочено решение', resolution_overdue),
    }
    if is_staff():
        views.update(mine=('Назначены мне', and_(active, Ticket.assignee_id == get_current_user().id)),
                     free=('Без исполнителя', and_(active, Ticket.assignee_id.is_(None))))
    views['done'] = ('Выполненные', Ticket.status.in_(('resolved', 'closed')))
    views['all'] = ('Все', True)
    if (view not in views or (priority and priority not in PRIORITIES)
            or (status and status not in STATUSES) or (sla and sla not in sla_filters)):
        abort(400)
    if term:
        query = search_tickets(query, term)
    if priority:
        query = query.filter_by(priority=priority)
    if status:
        query = query.filter_by(status=status)
    if sla:
        query = query.filter(sla_filters[sla])
    page = query.filter(views[view][1]).options(
        joinedload(Ticket.organization), joinedload(Ticket.assignee), joinedload(Ticket.site),
    ).order_by(overdue.desc(), resolution_overdue.desc().nulls_last(), Ticket.updated_at.desc(), Ticket.id.desc()).paginate(
        page=max(1, args.get('page', 1, type=int)), per_page=25, error_out=False)
    unread = set(db.session.scalars(unread_ids().where(TicketEvent.ticket_id.in_([t.id for t in page.items]))))
    return render_template('helpdesk/index.html', page=page, views=views, view=view, unread=unread, site=site,
                           device=device, filters={'q': term, 'priority': priority, 'status': status, 'sla': sla,
                                                   'site_id': site.id if site else None,
                                                   'device_id': device.id if device else None})


@helpdesk_bp.get('/board')
def board():
    from templates.helpdesk.board import render_board
    return render_board(site_from, device_from)


@helpdesk_bp.post('/board/<int:ticket_id>/move')
def board_move(ticket_id):
    from templates.helpdesk.board import move_ticket
    return move_ticket(ticket_id)


@helpdesk_bp.route('/new', methods=['GET', 'POST'])
def create():
    orgs, _ = selected_organization_scope()
    post = request.method == 'POST'
    values = request.form if post else request.args
    chat_mode = applicant_only() or values.get('chat') == '1'
    if post and chat_mode:
        token = values.get('csrf_token', '')
        if not token or not token.isascii() or not hmac.compare_digest(token, session.get('browser_csrf_token', '')):
            abort(403)
    if post and 'requester_id' in values and (not chat_mode or not is_staff()):
        abort(403)
    org_id = values.get('organization_id')
    if not org_id and not post and len(orgs) == 1:
        org_id = str(orgs[0].id)
    org = next((o for o in orgs if str(o.id) == org_id), None)
    if not org:
        if post or org_id:
            abort(403)
        return render_template('helpdesk/form.html', organizations=orgs, org=None, chat_mode=chat_mode, csrf=browser_csrf_token())
    site = site_from(values.get('site_id'), org)
    sites = devices = links = []
    if can_link('sites', P.sites_read):
        sites = Site.query.filter_by(organization_id=org.id, archived=False).order_by(Site.name).all()
    if can_link('devices', P.devices_read):
        devices = Device.query.filter_by(organization_id=org.id).order_by(Device.name).all()
        table = SITE_LINKS['devices']
        if sites:
            links = db.session.execute(select(table).where(
                table.c.site_id.in_([s.id for s in sites]), table.c.resource_id.in_([d.id for d in devices]),
            )).all()
    linked = {}
    for sid, did in links:
        linked.setdefault(did, []).append(sid)
    device = None
    if values.get('device_id'):
        did = record_id(values['device_id'])
        device = next((d for d in devices if d.id == did), None)
        if not device or (site and site.id not in linked.get(did, [])):
            abort(404)
    requesters = requesters_for(org).all() if chat_mode and is_staff() else []
    requester = None
    if post and values.get('requester_id'):
        requester = next((person for person in requesters if str(person.id) == values.get('requester_id')), None)
        if not requester:
            abort(403)
    create_key = str(uuid4())
    if post and chat_mode:
        try:
            create_key = str(UUID(values.get('request_key', '')))
        except ValueError:
            abort(400)
        prior = TicketEvent.query.filter_by(chat_request_key=create_key).first()
        if prior:
            candidate = visible_tickets().filter_by(id=prior.ticket_id, organization_id=org.id,
                requester_id=requester.id if requester else get_current_user().id).first()
            if not candidate or prior.author_id != get_current_user().id or candidate.title != values.get('title', '').strip() or candidate.description != values.get('description', '').strip():
                abort(409)
            return redirect(url_for('helpdesk.chats', ticket_id=candidate.id))
    if post:
        try:
            ticket, event = new_ticket(org, site, device, requester=requester)
            if chat_mode:
                event.chat_request_key = create_key
            commit_event(ticket, event)
        except IntegrityError:
            db.session.rollback()
            abort(409, 'Форма уже отправлена. Проверьте список заявок.')
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), 'error')
        else:
            return redirect(url_for('helpdesk.chats', ticket_id=ticket.id) if chat_mode else url_for('helpdesk.detail', ticket_id=ticket.id))
    return render_template('helpdesk/form.html', org=org, sites=sites, site=site,
                           devices=devices, linked=linked, selected_device=device, chat_mode=chat_mode,
                           requesters=requesters, csrf=browser_csrf_token(), create_key=create_key)


def ticket_query(ticket_id):
    return visible_tickets().filter(Ticket.id == ticket_id)


def event_query(ticket):
    return TicketEvent.query.filter_by(ticket_id=ticket.id)


def render_ticket(ticket):
    events = event_query(ticket).options(
        joinedload(TicketEvent.author), selectinload(TicketEvent.attachments),
    ).order_by(TicketEvent.id).all()
    return render_template(
        'helpdesk/detail.html', ticket=ticket, events=events, transitions=transitions(ticket),
        technicians=staff_for(ticket.organization).all() if is_staff() else [],
        has_unread=db.session.scalar(unread_ids().where(TicketEvent.ticket_id == ticket.id)) is not None,
        can_article=is_staff() and can_link('articles', P.articles_manage) and bool(ticket.resolution),
    )


@helpdesk_bp.route('/<int:ticket_id>', methods=['GET', 'POST'])
def detail(ticket_id):
    query = ticket_query(ticket_id)
    if request.method == 'GET':
        return render_ticket(query.first_or_404())
    ticket = query.with_for_update().first_or_404()
    latest = event_query(ticket).order_by(TicketEvent.id.desc()).first()
    if request.form.get('version') != str(latest.id):
        db.session.rollback()
        flash('Заявка уже изменилась. Проверьте историю перед повторной отправкой.', 'warning')
        return render_ticket(ticket), 409
    try:
        commit_event(ticket, change_ticket(ticket))
    except ValueError as exc:
        db.session.rollback()
        flash(str(exc), 'error')
        return render_ticket(ticket), 400
    return redirect(url_for('helpdesk.detail', ticket_id=ticket.id))


@helpdesk_bp.post('/<int:ticket_id>/read')
def read(ticket_id):
    ticket = ticket_query(ticket_id).first_or_404()
    event = event_query(ticket).filter_by(id=record_id(request.form.get('version', ''))).first_or_404()
    mark_read(ticket, event.id)
    db.session.commit()
    return redirect(url_for('helpdesk.detail', ticket_id=ticket_id))


@helpdesk_bp.get('/<int:ticket_id>/files/<int:file_id>')
def download(ticket_id, file_id):
    ticket = ticket_query(ticket_id).first_or_404()
    file = TicketAttachment.query.join(TicketEvent).filter(
        TicketEvent.ticket_id == ticket.id, TicketAttachment.id == file_id,
    ).first_or_404()
    return send_from_directory(directory(), file.storage_key, as_attachment=True,
                               download_name=file.filename, mimetype='application/octet-stream')


@helpdesk_bp.get('/statistics')
def statistics():
    from templates.helpdesk.statistics import statistics_view
    return statistics_view()


@helpdesk_bp.get('/chats')
@helpdesk_bp.get('/chats/<int:ticket_id>')
def chats(ticket_id=None):
    from templates.helpdesk.support_chat import render_chat
    return render_chat(ticket_id)


@helpdesk_bp.get('/chats/feed')
def chats_feed():
    from templates.helpdesk.support_chat import chat_feed
    return chat_feed()


@helpdesk_bp.post('/chats/<int:ticket_id>/action')
def chat_action(ticket_id):
    from templates.helpdesk.support_chat import perform_action
    return perform_action(ticket_id)
