"""Explicit, bounded device batches with signed, expiring previews."""

import hashlib
import json
from hmac import compare_digest

from flask import (
    abort,
    current_app,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from itsdangerous import BadData, URLSafeTimedSerializer
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from models import SITE_LINKS, Device, PrinterEvent, Site, db
from templates.auth.admin_scope import admin_csrf, admin_event
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import (
    get_current_user,
    get_current_user_permissions,
    permissions_required_all,
)
from templates.roles.permissions import Permissions as P
from templates.warehouse.scope import tracked_ids

MAX_BATCH = 50
MAX_SITES = 200
STATUSES = ('В использовании', 'На складе', 'В ремонте', 'Резерв')
TYPES = ('Ноутбук', 'ПК', 'Монитор', 'Принтер', 'МФУ', 'Сканер', 'Сервер',
         'Сетевое оборудование', 'Телефон', 'Мини ПК', 'Одноплатный компьютер', 'ИБП', 'Другое')
LABELS = {'status': 'Статус', 'type': 'Тип устройства', 'site': 'Привязка к площадке'}


def site_access():
    return {P.sites_read, P.sites_manage}.issubset(get_current_user_permissions()) and is_module_enabled('sites')


def check_access():
    if not get_current_user() or not is_module_enabled('devices'):
        abort(403)
    selected_organization_scope()
    admin_csrf()


def _digest(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True,
                                     separators=(',', ':')).encode()).hexdigest()


def _serializer():
    return URLSafeTimedSerializer(current_app.secret_key, salt='device-bulk-v1')


def _selection_key():
    return str(selected_organization_scope()[1])


def _id(value):
    if not isinstance(value, str) or not value.isascii() or not value.isdecimal() or len(value) > 10:
        abort(400, description='Некорректный идентификатор.')
    number = int(value)
    if not 0 < number <= 2_147_483_647:
        abort(400, description='Некорректный идентификатор.')
    return number


def _ids(values):
    if not 1 <= len(values) <= MAX_BATCH:
        abort(400, description=f'Выберите от 1 до {MAX_BATCH} устройств.')
    ids = sorted(_id(value) for value in values)
    if len(set(ids)) != len(ids):
        abort(400, description='Устройство указано повторно.')
    return ids


def _devices(ids, *, lock=False):
    organizations, _ = selected_organization_scope()
    query = Device.query.filter(Device.organization_id.in_([org.id for org in organizations]),
                                Device.id.in_(ids)).order_by(Device.id)
    if lock:
        query = query.populate_existing().with_for_update()
    rows = query.all()
    if len(rows) != len(ids):
        abort(404, description='Выбранные устройства недоступны. Обновите список.')
    return rows


def _target(operation, value, rows, *, lock=False):
    if ((operation == 'status' and value in STATUSES)
            or (operation == 'type' and value in TYPES)):
        return value
    if operation != 'site':
        abort(400, description='Выберите допустимое значение.')
    if not site_access():
        abort(403)
    organizations = {row.organization_id for row in rows}
    if len(organizations) != 1:
        abort(400, description='Для привязки выберите устройства одной организации.')
    query = Site.query.filter(Site.id == _id(value), Site.organization_id.in_(organizations), Site.archived.is_(False))
    if lock:
        query = query.populate_existing().with_for_update()
    site = query.first_or_404(description='Площадка недоступна или архивирована.')
    return site


def _preview(rows, operation, target):
    """Compute current state and restrictions; never accept values from the preview form."""
    tracked = tracked_ids(rows)
    ids = [row.id for row in rows]
    printers = set()
    linked = set()
    if operation == 'type':
        printers = {row[0] for row in db.session.query(PrinterEvent.device_id).filter(
            PrinterEvent.device_id.in_(ids)).distinct()}
    elif operation == 'site':
        table = SITE_LINKS['devices']
        linked = set(db.session.scalars(db.select(table.c.resource_id).where(
            table.c.site_id == target.id, table.c.resource_id.in_(ids))))
    result = []
    snapshots = []
    for device in rows:
        if operation == 'site':
            previous = 'Уже привязано' if device.id in linked else 'Нет связи с выбранной площадкой'
            proposed = 'Привязано: ' + target.name
            changed = device.id not in linked
        else:
            previous = getattr(device, operation)
            proposed = target
            changed = previous != proposed
        restriction = None
        if changed and operation in ('status', 'site') and device.id in tracked:
            restriction = 'Устройство учитывается на складе. Используйте складские операции.'
        elif changed and operation == 'type' and device.id in printers:
            restriction = 'Имеется история обслуживания принтера. Тип менять нельзя.'
        result.append({'id': device.id, 'name': device.name,
                       'organization': device.organization.name, 'before': previous,
                       'after': proposed, 'changed': changed, 'restriction': restriction})
        snapshots.append([device.id, device.name, device.organization_id, previous,
                          device.id in tracked, device.id in printers, changed, restriction])
    fingerprint = _digest([operation, [target.id, target.name] if operation == 'site' else target, snapshots])
    return result, fingerprint


def _one(name):
    values = request.form.getlist(name)
    if len(values) != 1:
        abort(400, description='Некорректная форма массового изменения.')
    return values[0]


def _sqlite_write_lock():
    # PostgreSQL uses sorted row locks. SQLite has no FOR UPDATE; obtain its
    # write reservation before re-reading the preview so two clients cannot
    # both commit a stale selection. Legacy sqlite3 SELECTs don't begin a
    # physical transaction even if SQLAlchemy has a logical transaction.
    if db.session.get_bind().dialect.name == 'sqlite':
        connection = db.session.connection()
        if not connection.connection.driver_connection.in_transaction:
            connection.exec_driver_sql('BEGIN IMMEDIATE')


def list_values(rows):
    """Small same-scope target selector; no hidden organization metadata."""
    if not {P.devices_read, P.devices_manage}.issubset(get_current_user_permissions()) or not rows:
        return {}
    organizations, _ = selected_organization_scope()
    allowed_orgs = {org.id for org in organizations}
    eligible = {row.id for row in rows if row.organization_id in allowed_orgs}
    if not eligible:
        return {}
    sites = []
    if site_access():
        orgs = {row.organization_id for row in rows if row.id in eligible}
        sites = Site.query.options(joinedload(Site.organization)).filter(
            Site.organization_id.in_(orgs), Site.archived.is_(False)).order_by(
            Site.name, Site.id).limit(MAX_SITES + 1).all()
    return {'eligible': eligible, 'csrf': browser_csrf_token(), 'maximum': MAX_BATCH,
            'statuses': STATUSES, 'types': TYPES, 'sites': sites[:MAX_SITES],
            'sites_limited': len(sites) > MAX_SITES}


def register_bulk_routes(blueprint):
    @blueprint.post('/devices/bulk/preview')
    @permissions_required_all([P.devices_read, P.devices_manage])
    def bulk_preview():
        check_access()
        ids = _ids(request.form.getlist('device_id'))
        operation = _one('operation')
        if operation not in LABELS:
            abort(400)
        value = _one(operation)
        rows = _devices(ids)
        target = _target(operation, value, rows)
        preview, fingerprint = _preview(rows, operation, target)
        can_apply = any(row['changed'] for row in preview) and not any(row['restriction'] for row in preview)
        token = _serializer().dumps({'actor': get_current_user().id, 'scope': _selection_key(),
                                    'session': _digest(browser_csrf_token()), 'ids': ids,
                                    'operation': operation, 'target': value, 'fingerprint': fingerprint}) if can_apply else None
        response = make_response(render_template('devices/bulk_preview.html', rows=preview, label=LABELS[operation],
                                                token=token, csrf=browser_csrf_token()))
        response.cache_control.no_store = True
        return response

    @blueprint.post('/devices/bulk/apply')
    @permissions_required_all([P.devices_read, P.devices_manage])
    def bulk_apply():
        check_access()
        if _one('confirmed') != 'yes':
            abort(400, description='Подтвердите изменения.')
        token = _one('preview')
        if len(token) > 4096:
            abort(400)
        try:
            data = _serializer().loads(token, max_age=600)
            if (data['actor'] != get_current_user().id or data['scope'] != _selection_key()
                    or not compare_digest(data['session'], _digest(session['browser_csrf_token']))
                    or data['operation'] not in LABELS):
                raise ValueError
            ids = _ids([str(value) for value in data['ids']])
        except (BadData, ValueError, TypeError, KeyError):
            abort(409, description='Предпросмотр недействителен или устарел. Повторите выбор.')
        operation = data['operation']
        value = data['target']
        try:
            _sqlite_write_lock()
            rows = _devices(ids, lock=True)
            target = _target(operation, value, rows, lock=True)
            preview, fingerprint = _preview(rows, operation, target)
            if (not compare_digest(data['fingerprint'], fingerprint)
                    or any(row['restriction'] for row in preview)
                    or not any(row['changed'] for row in preview)):
                abort(409, description='Данные изменились. Ни одно устройство не изменено. Повторите предпросмотр.')
            count = 0
            for device, row in zip(rows, preview, strict=True):
                if not row['changed']:
                    continue
                if operation == 'site':
                    db.session.execute(SITE_LINKS['devices'].insert().values(site_id=target.id, resource_id=device.id))
                else:
                    setattr(device, operation, target)
                admin_event('devices', device.id, 'bulk_' + operation, device.organization_id)
                count += 1
            db.session.commit()
        except SQLAlchemyError:
            db.session.rollback()
            abort(409, description='Не удалось сохранить весь набор. Ни одно изменение не сохранено.')
        flash(f'Массовое изменение выполнено. Изменено устройств: {count}.', 'success')
        return redirect(url_for('devices.devices'), code=303)
