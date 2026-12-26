from datetime import datetime, timedelta

from flask import (Blueprint, abort, flash, redirect, render_template, request,
                   send_from_directory, url_for)
from sqlalchemy import and_, select
from sqlalchemy.orm import joinedload, selectinload
from werkzeug.exceptions import Forbidden

from models import SITE_LINKS, Device, Site, Ticket, TicketAttachment, TicketEvent, db
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.helpdesk.files import directory
from templates.helpdesk.scope import (OPEN, PRIORITIES, RESPONSE_MINUTES, STATUSES, can_access,
                                      is_staff, overdue_response, search_tickets, staff_for, unread_ids, visible_tickets)
from templates.helpdesk.sla import RESOLUTION_HOURS, RESOLUTION_LABELS, overdue_resolution, resolution_filters, resolution_state
from templates.helpdesk.workflow import change_ticket, commit_event, mark_read, new_ticket, transitions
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
    return dict(statuses=STATUSES, priorities=PRIORITIES, response_minutes=RESPONSE_MINUTES,
                resolution_hours=RESOLUTION_HOURS, resolution_labels=RESOLUTION_LABELS, resolution_state=resolution_state,
                staff=is_staff(), actor=get_current_user(), now=datetime.utcnow(), active_statuses=OPEN,
                show_sites=can_link('sites', P.sites_read), show_devices=can_link('devices', P.devices_read),
                moscow=lambda t: (t + timedelta(hours=3)).strftime('%d.%m.%Y %H:%M'))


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
    now = datetime.utcnow()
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
    org_id = values.get('organization_id')
    if not org_id and not post and len(orgs) == 1:
        org_id = str(orgs[0].id)
    org = next((o for o in orgs if str(o.id) == org_id), None)
    if not org:
        if post or org_id:
            abort(403)
        return render_template('helpdesk/form.html', organizations=orgs, org=None)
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
    if post:
        try:
            ticket, event = new_ticket(org, site, device)
            commit_event(ticket, event)
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), 'error')
        else:
            return redirect(url_for('helpdesk.detail', ticket_id=ticket.id))
    return render_template('helpdesk/form.html', org=org, sites=sites, site=site,
                           devices=devices, linked=linked, selected_device=device)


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
