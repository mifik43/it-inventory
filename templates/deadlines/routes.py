import hmac
from datetime import timedelta

from flask import (
    Blueprint,
    abort,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import joinedload

from models import DeadlineEvent, Device, ServiceDeadline, Site, db
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.deadlines.assets import render_assets
from templates.deadlines.service import (
    ASSET_KINDS,
    HOST_KINDS,
    KINDS,
    RETIRED_STATUS,
    due_date,
    host_name,
    next_service,
    today,
)
from templates.roles.permissions import Permissions as P

deadlines_bp = Blueprint('deadlines', __name__, url_prefix='/deadlines')


def readable():
    return ({P.devices_read, P.deadlines_read}.issubset(get_current_user_permissions()) and is_module_enabled('devices')
            and is_module_enabled('deadlines'))


def manage():
    return {P.devices_manage, P.deadlines_manage}.issubset(get_current_user_permissions())


def sites_enabled():
    return P.sites_read in get_current_user_permissions() and is_module_enabled('sites')


def scoped():
    orgs, _ = selected_organization_scope()
    return ServiceDeadline.query.filter(ServiceDeadline.organization_id.in_([o.id for o in orgs]))


@deadlines_bp.before_request
def authorize():
    if not readable():
        abort(403)
    if request.method == 'POST':
        if not manage():
            abort(403)
        token = request.form.get('csrf_token', '')
        if not token or not token.isascii() or not hmac.compare_digest(token, session.get('browser_csrf_token', '')):
            abort(400)


@deadlines_bp.context_processor
def common():
    return {'kinds': KINDS, 'today': today(), 'manage': manage(), 'show_sites': sites_enabled(),
                'csrf': browser_csrf_token()}


@deadlines_bp.app_context_processor
def linked_deadlines():
    if request.endpoint not in ('sites.detail', 'inventory.device', 'devices.card') or not readable():
        return {}
    key = 'site_id' if request.endpoint == 'sites.detail' else 'device_id'
    if key == 'site_id' and not sites_enabled():
        return {}
    model = Site if key == 'site_id' else Device
    rows = scoped().join(model, getattr(ServiceDeadline, key) == model.id).filter(
        model.id == request.view_args[key], model.organization_id == ServiceDeadline.organization_id,
        ServiceDeadline.archived.is_(False),
    ).order_by(ServiceDeadline.due_on, ServiceDeadline.id).limit(5).all()
    return {'linked_deadlines': rows, 'deadline_kinds': KINDS, 'deadline_today': today(),
                'deadline_filter': {key: request.view_args[key]}, 'deadline_manage': manage()}


@deadlines_bp.get('/assets')
def assets():
    return render_assets(manage())


@deadlines_bp.get('/')
def index():
    now = today()
    view = request.args.get('view', 'active')
    kind = request.args.get('kind', '')
    term = request.args.get('q', '').strip()[:100]
    views = {'active': 'Все активные', 'past': 'Просрочено', 'soon': 'Ближайшие 30 дней', 'archive': 'Архив'}
    if view not in views or kind and kind not in KINDS:
        abort(400)
    query = scoped().filter_by(archived=view == 'archive')
    if view == 'soon':
        query = query.filter(ServiceDeadline.due_on.between(now, now + timedelta(days=30)))
    if view == 'past':
        query = query.filter(ServiceDeadline.due_on < now)
    if kind:
        query = query.filter_by(kind=kind)
    if term:
        query = query.filter(or_(ServiceDeadline.title.ilike(f'%{term}%'), ServiceDeadline.owner.ilike(f'%{term}%')))
    links = {}
    for key, model in [('device_id', Device), ('site_id', Site)]:
        if request.args.get(key):
            if key == 'site_id' and not sites_enabled():
                abort(403)
            links[key] = request.args.get(key, type=int)
            query = query.join(model, getattr(ServiceDeadline, key) == model.id).filter(
                model.id == links[key], model.organization_id == ServiceDeadline.organization_id)
    page = query.options(joinedload(ServiceDeadline.organization)).order_by(
        ServiceDeadline.due_on, ServiceDeadline.id).paginate(
        page=max(1, request.args.get('page', 1, type=int)), per_page=30, error_out=False)
    return render_template('deadlines/index.html', page=page, views=views, view=view, kind=kind, term=term, links=links)


def field(name, limit):
    value = request.form.get(name, '').strip()
    if len(value) > limit or '\x00' in value:
        raise ValueError('Проверьте длину и формат полей.')
    return value


def event(row, action, previous=None, result=None):
    row.version = (row.version or 0) + 1
    try:
        db.session.add(row)
        db.session.flush()
        db.session.add(DeadlineEvent(deadline_id=row.id, author_id=get_current_user().id, action=action,
                                     old_due=previous, new_due=None if row.archived else row.due_on, result=result))
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, 'Активный срок этого типа уже существует или запись изменилась. Обновите страницу.')
    return redirect(url_for('deadlines.detail', record_id=row.id))


def record(record_id):
    query = scoped().filter_by(id=record_id)
    if request.method == 'GET':
        return query.first_or_404()
    row = query.with_for_update().first_or_404()
    if request.form.get('version') != str(row.version):
        abort(409, description='Запись уже изменилась. Обновите страницу.')
    return row


def selected_id(key, options):
    value = request.form.get(key)
    if not value:
        return None
    if value not in {str(o.id) for o in options}:
        abort(403)
    return int(value)


def form(org, row=None):
    devices = Device.query.filter_by(organization_id=org.id).order_by(Device.name).all()
    sites = []
    if sites_enabled():
        available = Site.archived.is_(False)
        if row and row.site_id:
            available = or_(available, Site.id == row.site_id)
        sites = Site.query.filter(Site.organization_id == org.id, available).order_by(Site.name).all()
    values = request.form if request.method == 'POST' else request.args
    if request.method == 'POST':
        try:
            kind = row.kind if row else values.get('kind')
            title = field('title', 200)
            if kind not in KINDS or not title or not title.isprintable():
                raise ValueError('Выберите тип и укажите название.')
            if kind in HOST_KINDS:
                title = host_name(title)
            due = due_date(values.get('due_on', ''), request.files.get('certificate'), kind, title)
            raw = (values.get('interval_days') or '0') if kind == 'maintenance' else '0'
            if len(raw) > 4 or not raw.isascii() or not raw.isdigit() or int(raw) > 3650:
                raise ValueError('Укажите интервал от 0 до 3650 дней.')
            interval = int(raw)
            device_id = selected_id('device_id', devices)
            if kind in ASSET_KINDS:
                selected_device = next((d for d in devices if d.id == device_id), None)
                if not selected_device or selected_device.status == RETIRED_STATUS:
                    raise ValueError('Выберите действующее устройство для гарантии или замены.')
                if row and row.device_id != device_id:
                    raise ValueError('Нельзя перенести срок на другое устройство. Создайте новый срок.')
            site_id = selected_id('site_id', sites) if sites_enabled() else (row.site_id if row else None)
            owner, note = field('owner', 120), field('note', 2000)
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), 'error')
        else:
            previous = row.due_on if row else None
            item = row or ServiceDeadline(organization_id=org.id, kind=kind)
            item.title, item.due_on, item.interval_days = title, due, interval
            item.owner, item.note, item.device_id, item.site_id = owner, note, device_id, site_id
            return event(item, 'Изменено' if row else 'Создано', previous)
    return render_template('deadlines/form.html', org=org, row=row, values=values,
                           devices=devices, sites=sites), 400 if request.method == 'POST' else 200


@deadlines_bp.route('/new', methods=['GET', 'POST'])
def create():
    if not manage():
        abort(403)
    orgs, _ = selected_organization_scope()
    values = request.form if request.method == 'POST' else request.args
    if values.get('site_id') and not sites_enabled():
        abort(403)
    oid = values.get('organization_id', type=int)
    if request.method == 'GET' and not values.get('organization_id'):
        if len(orgs) != 1:
            return render_template('deadlines/choose.html', orgs=orgs)
        oid = orgs[0].id
    org = next((o for o in orgs if o.id == oid), None)
    if not org:
        abort(403)
    return form(org)


@deadlines_bp.route('/<int:record_id>/edit', methods=['GET', 'POST'])
def edit(record_id):
    if not manage():
        abort(403)
    row = record(record_id)
    if row.archived:
        abort(409)
    return form(row.organization, row)


@deadlines_bp.route('/<int:record_id>', methods=['GET', 'POST'])
def detail(record_id):
    row = record(record_id)
    if request.method == 'POST':
        action = request.form.get('action')
        old = row.due_on
        if action == 'restore' and row.archived:
            if row.kind in ASSET_KINDS and (not row.device or row.device.organization_id != row.organization_id
                                            or row.device.status == RETIRED_STATUS):
                abort(409, 'Восстановление возможно только для действующего устройства этой организации.')
            row.archived = False
            return event(row, 'Восстановлено')
        if row.archived:
            abort(409)
        if action == 'archive':
            row.archived = True
            return event(row, 'Перенесено в архив', old)
        if action != 'complete':
            abort(400)
        try:
            result = field('result', 2000)
            if row.kind in ASSET_KINDS and (not row.device or row.device.organization_id != row.organization_id
                                            or row.device.status == RETIRED_STATUS):
                abort(409, 'Устройство неактивно или больше не принадлежит этой организации.')
            if row.kind == 'replacement':
                if not result:
                    raise ValueError('Опишите результат замены.')
                row.archived = True
                return event(row, 'Замена выполнена', old, result)
            if row.kind == 'maintenance':
                if not result:
                    raise ValueError('Опишите выполненные работы.')
                due = next_service(row)
                row.archived = due is None
                row.due_on = due or old
                return event(row, 'Работы выполнены', old, result)
            due = due_date(request.form.get('due_on', ''), request.files.get('certificate'), row.kind, row.title)
            if due <= old or due <= today():
                raise ValueError('После продления срок должен быть позже текущего срока и сегодняшней даты.')
            row.due_on = due
            return event(row, 'Продлено', old, result)
        except ValueError as exc:
            db.session.rollback()
            flash(str(exc), 'error')
    history = DeadlineEvent.query.filter_by(deadline_id=row.id).options(joinedload(DeadlineEvent.author)).order_by(
        DeadlineEvent.id.desc()).all()
    return render_template('deadlines/detail.html', row=row, history=history,
                           next_due=next_service(row)), 400 if request.method == 'POST' else 200
