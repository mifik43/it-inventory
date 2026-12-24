from datetime import date

from flask import Blueprint, abort, flash, redirect, render_template, request, session, url_for
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from models import SITE_LINKS, Device, Site, Ticket, db
from templates.availability.routes import can_read as can_read_monitoring, site_states
from templates.warehouse.scope import is_tracked, tracked_ids
from templates.helpdesk.scope import OPEN, STATUSES, can_access, visible_tickets
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions, permissions_required
from templates.roles.permissions import Permissions as P
from templates.sites.availability import SITE_STATES, site_availability
from templates.sites.resources import (SECTIONS, available, candidates, checked_resource_id,
                                       linked_rows, site_connections)
from templates.sites.scope import search_sites, visible_sites
from templates.todo.todo import task_form

sites_bp = Blueprint('sites', __name__, url_prefix='/sites')


@sites_bp.before_request
def require_site_access():
    if P.sites_read not in get_current_user_permissions():
        abort(403)


def _site(site_id, *, active=False):
    site = visible_sites().filter(Site.id == site_id).first_or_404()
    if active and site.archived:
        abort(409, description='Сначала восстановите объект из архива.')
    return site


@sites_bp.get('/')
def index():
    term = request.args.get('q', '').strip()[:100]
    archived = request.args.get('archived') == '1'
    state = request.args.get('state', '')
    if state and (archived or state not in SITE_STATES):
        abort(400)
    query = visible_sites()
    monitor = not archived and can_read_monitoring()
    if monitor:
        availability = site_availability(query)
        query = query.join(availability, availability.c.site_id == Site.id).add_columns(availability.c.state)
        if state:
            query = query.filter(availability.c.state == state)
    else:
        if state:
            abort(403)
        query = query.filter(Site.archived.is_(archived))
    if term:
        query = search_sites(query, term)
    page = query.options(joinedload(Site.organization)).order_by(Site.city, Site.name, Site.id).paginate(
        page=max(1, request.args.get('page', 1, type=int)), per_page=24, error_out=False,
    )
    return render_template('sites/index.html', page=page, archived=archived, term=term,
                           states=SITE_STATES if monitor else {}, state=state,
                           can_manage=P.sites_manage in get_current_user_permissions())


def _form(site=None):
    organizations, _ = selected_organization_scope()
    if request.method == 'POST':
        org_id = request.form.get('organization_id', str(site.organization_id) if site else '')
        if org_id not in {str(org.id) for org in organizations} or (site and int(org_id) != site.organization_id):
            abort(403)
        values = {key: request.form.get(key, '').strip()
                  for key in ('name', 'city', 'address', 'contact_person', 'phone', 'notes')}
        if not values['name']:
            flash('Укажите название объекта.', 'error')
        elif any(len(value) > (Site.__table__.c[key].type.length or 5000) for key, value in values.items()):
            flash('Сократите текст в полях объекта.', 'error')
        else:
            record = site or Site(organization_id=int(org_id))
            for key, value in values.items():
                setattr(record, key, value)
            db.session.add(record)
            try:
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                flash('Не удалось сохранить объект. Проверьте организацию и уникальность названия.', 'error')
            else:
                flash('Паспорт объекта сохранён.', 'success')
                return redirect(url_for('sites.detail', site_id=record.id))
    return render_template('sites/form.html', site=site, organizations=organizations)


@sites_bp.route('/new', methods=['GET', 'POST'])
@permissions_required(P.sites_manage)
def create():
    return _form()


@sites_bp.route('/<int:site_id>/edit', methods=['GET', 'POST'])
@permissions_required(P.sites_manage)
def edit(site_id):
    return _form(_site(site_id, active=True))


@sites_bp.post('/<int:site_id>/archive')
@permissions_required(P.sites_manage)
def archive(site_id):
    site = _site(site_id)
    value = request.form.get('archived')
    if value not in ('0', '1'):
        abort(400)
    site.archived = value == '1'
    db.session.commit()
    flash('Объект перенесён в архив.' if site.archived else 'Объект восстановлен.', 'success')
    return redirect(url_for('sites.detail', site_id=site.id))


@sites_bp.get('/<int:site_id>')
def detail(site_id):
    site = _site(site_id)
    permissions = get_current_user_permissions()
    sections = {}
    for kind, (label, icon, _) in SECTIONS.items():
        if available(kind):
            sections[kind] = dict(label=label, icon=icon, rows=linked_rows(site, kind))
    tasks = sections.get('todo', {}).get('rows', [])
    tickets = None
    if can_access():
        query = visible_tickets().filter_by(site_id=site.id).filter(Ticket.status.in_(OPEN))
        tickets = query.order_by(Ticket.updated_at.desc()).paginate(page=1, per_page=5)
    return render_template(
        'sites/detail.html', site=site, sections=sections, today=date.today(),
        connections=site_connections(site, sections),
        device_states=site_states(site, sections.get('devices', {}).get('rows', [])),
        needs_cube_selection=session.get('current_org_id', get_current_user().organization_id) is None,
        tickets=tickets, ticket_statuses=STATUSES,
        tracked_ids=tracked_ids(sections.get('devices', {}).get('rows', [])),
        open_tasks=sum(not task.is_completed for task in tasks),
        can_manage=P.sites_manage in permissions, can_task=P.todo_manage in permissions,
    )


@sites_bp.route('/<int:site_id>/tasks/new', methods=['GET', 'POST'])
@permissions_required(P.todo_manage)
def new_task(site_id):
    if not available('todo'):
        abort(403)
    return task_form(site=_site(site_id, active=True))


@sites_bp.get('/<int:site_id>/links/<kind>')
@permissions_required(P.sites_manage)
def choose(site_id, kind):
    site = _site(site_id, active=True)
    if not available(kind):
        abort(403)
    term = request.args.get('q', '').strip()[:100]
    page = max(1, min(1000000, request.args.get('page', 1, type=int)))
    rows, more = candidates(site, kind, term, page)
    return render_template('sites/choose.html', site=site, kind=kind, label=SECTIONS[kind][0],
                           rows=rows, more=more, page=page, term=term, today=date.today())


@sites_bp.post('/<int:site_id>/links/<kind>')
@permissions_required(P.sites_manage)
def change_link(site_id, kind):
    site = _site(site_id, active=True)
    if not available(kind):
        abort(403)
    action = request.form.get('action')
    if action not in ('link', 'unlink'):
        abort(400)
    resource_id = checked_resource_id(site, kind, request.form.get('resource_id', ''), unlink=action == 'unlink')
    if kind == 'devices':
        Device.query.filter_by(id=resource_id, organization_id=site.organization_id).with_for_update().first_or_404()
        if is_tracked(resource_id):
            abort(409, description='Для перемещения устройства используйте склад.')
    table = SITE_LINKS[kind]
    try:
        if action == 'link':
            db.session.execute(table.insert().values(site_id=site.id, resource_id=resource_id))
        else:
            db.session.execute(table.delete().where(table.c.site_id == site.id, table.c.resource_id == resource_id))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        flash('Связь уже существует или запись была удалена. Обновите список.', 'warning')
    else:
        flash('Запись привязана.' if action == 'link' else 'Связь удалена. Исходная запись сохранена.', 'success')
    return redirect(url_for('sites.detail', site_id=site.id, _anchor=kind))
