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

from models import (
    SITE_LINKS,
    AuditEvent,
    Device,
    Site,
    Ticket,
    TicketAttachment,
    TicketEvent,
    db,
)
from templates.auth.admin_scope import admin_csrf, lock_admin_changes
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.helpdesk import services
from templates.helpdesk.applicant import applicant_only
from templates.helpdesk.files import directory, same_uploaded_files
from templates.helpdesk.ordering import SORTS, ordering, sort_from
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
from templates.helpdesk.service_models import ServiceCatalogSetting, ServiceRequest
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
from templates.itsm.common import utcnow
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
    return {'service_snapshot': lambda ticket: db.session.get(ServiceRequest, ticket.id), 'statuses': STATUSES, 'priorities': PRIORITIES, 'response_minutes': RESPONSE_MINUTES,
                'resolution_hours': RESOLUTION_HOURS, 'resolution_labels': RESOLUTION_LABELS, 'resolution_state': resolution_state,
                'staff': is_staff(), 'actor': get_current_user(), 'now': datetime.utcnow(), 'active_statuses': OPEN,  # noqa: DTZ003 - legacy naive UTC clock
                'can_manage_services': services.can_manage(), 'show_sites': can_link('sites', P.sites_read), 'show_devices': can_link('devices', P.devices_read),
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
    sort = sort_from(args)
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
    ).order_by(*ordering(sort, now)).paginate(
        page=max(1, args.get('page', 1, type=int)), per_page=25, error_out=False)
    unread = set(db.session.scalars(unread_ids().where(TicketEvent.ticket_id.in_([t.id for t in page.items]))))
    return render_template('helpdesk/index.html', page=page, views=views, view=view, unread=unread, site=site,
                           device=device, sorts=SORTS, filters={'q': term, 'priority': priority, 'status': status, 'sla': sla, 'sort': sort,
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
    service_code = values.get('service_code') or None
    if len(values.getlist('service_code')) > 1:
        abort(400)
    chat_mode = bool(service_code) or applicant_only() or values.get('chat') == '1'
    if post and service_code:
        admin_csrf()
        lock_admin_changes()
        if not can_access():
            abort(403)
        orgs, _ = selected_organization_scope()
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
        return render_template('helpdesk/form.html', organizations=orgs, org=None, chat_mode=chat_mode, csrf=browser_csrf_token(), service_code=service_code)
    service = None
    structured = None
    if service_code:
        if post:
            services.lock_organization(org)
        service = services.select_service(org, service_code)
        if post:
            structured = services.compile_request(service)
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
            expected = structured or (values.get('title', '').strip(), values.get('description', '').strip())
            snapshot = db.session.get(ServiceRequest, candidate.id) if candidate else None
            if (not candidate or prior.author_id != get_current_user().id
                    or (candidate.title, candidate.description) != expected
                    or (snapshot.code if snapshot else None) != service_code
                    or (service and (snapshot.catalog_revision != service['revision']
                                     or snapshot.schema_version != services.SCHEMA_VERSION))):
                abort(409)
            # A send-event key is not a request-creation key. Confirm the
            # original creation event before reading any stored attachment.
            initial = db.session.scalar(select(TicketEvent.id).where(
                TicketEvent.ticket_id == candidate.id).order_by(TicketEvent.id).limit(1))
            if prior.id != initial or prior.changes != 'Заявка создана' or prior.comment is not None:
                abort(409)
            if not same_uploaded_files(prior):
                abort(409, description='Вложения отличаются от ранее созданной заявки или оригинал недоступен. '
                      'Откройте ранее созданный чат, проверьте заявку и при необходимости отправьте нужные файлы новым сообщением.')
            return redirect(url_for('helpdesk.chats', ticket_id=candidate.id))
    if post:
        try:
            ticket, event = new_ticket(org, site, device, requester=requester, structured=structured)
            if service:
                services.attach_snapshot(ticket, service)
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
                           requesters=requesters, csrf=browser_csrf_token(), create_key=create_key,
                           service=service, schema_version=services.SCHEMA_VERSION)


def ticket_query(ticket_id):
    return visible_tickets().filter(Ticket.id == ticket_id)


def event_query(ticket):
    return TicketEvent.query.filter_by(ticket_id=ticket.id)


def _stale_reply_draft(ticket):
    # This is only the caller's unsent, bounded form content, not a stored draft.
    # Staff-only fields are projected using current rights, never arbitrary IDs.
    form = request.form
    comment = form.get('comment', '')
    draft = {'comment': comment[:10000], 'truncated': len(comment) > 10000,
             'attachments': any(file.filename for file in request.files.getlist('attachments'))}
    status = form.get('status', '')
    if status in STATUSES and (is_staff() or status in ('in_progress', 'closed')):
        draft['status'] = STATUSES[status]
    if is_staff():
        resolution = form.get('resolution', '')
        draft['resolution'] = resolution[:10000]
        draft['truncated'] |= len(resolution) > 10000
        priority = form.get('priority', '')
        if priority in PRIORITIES:
            draft['priority'] = PRIORITIES[priority]
        minutes = form.get('minutes', '')
        if minutes.isascii() and minutes.isdigit() and len(minutes) <= 4 and int(minutes) <= 1440:
            draft['minutes'] = minutes
        if 'assignee_id' in form:
            value = form.get('assignee_id', '')
            draft['assignee'] = 'Не назначен' if not value else 'Выбранный исполнитель недоступен'
            if value.isascii() and value.isdigit() and len(value) <= 10 and 0 < int(value) <= 2147483647:
                person = staff_for(ticket.organization).filter_by(id=int(value)).first()
                if person:
                    draft['assignee'] = person.display_name
    return draft


def render_ticket(ticket, *, stale_draft=None):
    events = event_query(ticket).options(
        joinedload(TicketEvent.author), selectinload(TicketEvent.attachments),
    ).order_by(TicketEvent.id).all()
    return render_template(
        'helpdesk/detail.html', ticket=ticket, events=events, transitions=transitions(ticket),
        technicians=staff_for(ticket.organization).all() if is_staff() else [],
        has_unread=db.session.scalar(unread_ids().where(TicketEvent.ticket_id == ticket.id)) is not None,
        can_article=is_staff() and can_link('articles', P.articles_manage) and bool(ticket.resolution),
        stale_draft=stale_draft,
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
        # Recheck visibility after releasing the write lock; never reissue a
        # fresh event version alongside previously submitted state changes.
        ticket = ticket_query(ticket_id).first_or_404()
        return render_ticket(ticket, stale_draft=_stale_reply_draft(ticket)), 409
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


@helpdesk_bp.get('/services')
def service_catalog():
    orgs, _ = selected_organization_scope()
    supplied = request.args.get('organization_id')
    org = next((o for o in orgs if str(o.id) == supplied), None) if supplied else (orgs[0] if len(orgs) == 1 else None)
    if supplied and not org:
        abort(403)
    return render_template('helpdesk/services.html', org=org, organizations=orgs,
                           services=[e for e in services.entries(org) if e['enabled']] if org else [],
                           manage=services.can_manage())


@helpdesk_bp.route('/services/manage', methods=['GET', 'POST'])
def service_manage():
    if request.method == 'POST':
        admin_csrf()
        lock_admin_changes()
    if not services.can_manage():
        abort(403)
    orgs, _ = selected_organization_scope()
    supplied = request.values.get('organization_id')
    org = next((o for o in orgs if str(o.id) == supplied), None) if supplied else (orgs[0] if len(orgs) == 1 and request.method == 'GET' else None)
    if (supplied or request.method == 'POST') and not org:
        abort(403)
    if request.method == 'POST':
        code = request.form.get('code', '')
        mode = request.form.get('enabled', '')
        if code not in services.SERVICES or mode not in ('yes','no') or request.form.get('organization_id') != str(org.id):
            abort(400)
        services.lock_organization(org)
        row = ServiceCatalogSetting.query.filter_by(organization_id=org.id, code=code).first()
        if request.form.get('revision') != str(row.revision if row else 0):
            abort(409, description='Каталог изменился. Обновите страницу.')
        if (row.enabled if row else True) == (mode == 'yes'):
            return redirect(url_for('helpdesk.service_manage', organization_id=org.id), 303)
        if row is None:
            row = ServiceCatalogSetting(organization_id=org.id, code=code, revision=0)
            db.session.add(row)
        row.enabled = mode == 'yes'
        row.revision += 1
        row.updated_at = utcnow()
        actor = get_current_user()
        row.updated_by = actor.id
        db.session.flush()
        db.session.add(AuditEvent(organization_id=org.id, actor_id=actor.id, actor=actor.username,
                                  resource='service_catalog', record_id=row.id,
                                  action='enabled' if row.enabled else 'disabled'))
        db.session.commit()
        return redirect(url_for('helpdesk.service_manage', organization_id=org.id), 303)
    return render_template('helpdesk/service_manage.html', org=org, organizations=orgs,
                           services=services.entries(org) if org else [], csrf=browser_csrf_token())
