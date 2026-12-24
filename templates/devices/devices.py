import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from urllib.parse import urlencode

from cryptography.hazmat.primitives import padding
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from sqlalchemy import func, or_
from sqlalchemy.orm import contains_eager

from logger import logger
from models import (
    Device,
    DeviceEquipment,
    DeviceMonitor,
    Organization,
    PasswordEntry,
    PasswordFolder,
    PrinterEvent,
    VaultReadEvent,
)
from templates.base.database_helper import db
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import (
    ALL_ORGANIZATIONS,
    filter_by_organization,
    get_user_visible_organizations,
)
from templates.base.requirements import (
    get_current_user,
    get_current_user_permissions,
    permissions_required,
)
from templates.devices.remote import (
    PORTS,
    connection_parameters,
    connection_summary,
    gateway_settings,
    identity_options,
    target,
)
from templates.password_manager.access import visible_entries
from templates.password_manager.crypto import decrypt_password
from templates.roles.permissions import Permissions
from templates.sites.scope import sites_for_records
from templates.warehouse.scope import is_tracked, tracked_ids

bluprint_devices_routes = Blueprint("devices", __name__)

def organizations_for_user():
    return sorted((o for o in get_user_visible_organizations(get_current_user()) if isinstance(o, Organization)), key=lambda o: o.name)


def scoped_devices():
    predicate = Device.organization_id.in_([o.id for o in organizations_for_user()])
    if Permissions.organizations_manage_all in get_current_user_permissions():
        predicate = predicate | Device.organization_id.is_(None)
    return Device.query.filter(predicate)


def selected_devices():
    org = session.get('current_org_id', get_current_user().organization_id)
    query = scoped_devices()
    return query if org == ALL_ORGANIZATIONS else filter_by_organization(query, Device, org)


def require_org(value, organizations):
    if str(value) not in {str(o.id) for o in organizations}:
        abort(400, description='Выберите доступную организацию')
    return int(value)


def search_devices(query, term, *, extra_columns=()):
    pattern = f'%{term}%'
    filters = [column.ilike(pattern) for column in (
        Device.name, Device.model, Device.serial_number, Device.assigned_to,
        Device.ip_address, Device.location, Device.type, Device.mac_address, *extra_columns,
    )]
    label = re.fullmatch(r'IT-([0-9]{1,10})', term, re.IGNORECASE)
    if label:
        filters.append(Device.id == int(label[1]))
    compact = re.sub(r'[:. -]', '', term)
    if re.fullmatch(r'[0-9a-fA-F]{4,12}', compact):
        mac = Device.mac_address
        for separator in (':', '-', '.', ' '):
            mac = func.replace(mac, separator, '')
        filters.append(mac.ilike(f'%{compact}%'))
    return query.filter(or_(*filters))


@bluprint_devices_routes.route('/devices')
@permissions_required([Permissions.devices_read])
def devices():
    search_query = request.args.get('q', '').strip()[:100]
    status_filter = request.args.get('status', '').strip()[:50]
    type_filter = request.args.get('type', '').strip()[:50]
    query = selected_devices()
    if search_query:
        query = search_devices(query, search_query)
    if status_filter:
        query = query.filter(Device.status == status_filter)
    if type_filter:
        query = query.filter(Device.type == type_filter)

    page_number = request.args.get('page', 1, type=int)
    pagination = query.order_by(Device.name, Device.id).paginate(
        page=max(page_number or 1, 1), per_page=25, error_out=False,
    )
    perms = get_current_user_permissions()
    return render_template(
        'devices/devices.html', devices=pagination.items, pagination=pagination,
        search_query=search_query, status_filter=status_filter, type_filter=type_filter,
        statuses=[row[0] for row in selected_devices().with_entities(Device.status).distinct().order_by(Device.status).all() if row[0]],
        device_types=[row[0] for row in selected_devices().with_entities(Device.type).distinct().order_by(Device.type).all() if row[0]],
        sites_by_record=sites_for_records('devices', pagination.items),
        tracked_ids=tracked_ids(pagination.items),
        can_manage=Permissions.devices_manage in perms,
    )

@bluprint_devices_routes.route('/add_device', methods=['GET', 'POST'])
@permissions_required([Permissions.devices_manage])
def add_device():
    user = get_current_user()
    current_org_id = session.get('current_org_id', user.organization_id)
    organizations = organizations_for_user()

    if request.method == 'POST':
        name = request.form['name']
        model = request.form.get('model', '')
        device_type = request.form['type']
        serial_number = request.form.get('serial_number', '').strip() or None
        mac_address = request.form.get('mac_address', '')
        ip_address = request.form.get('ip_address', '')
        location = request.form['location']
        status = request.form['status']
        assigned_to = request.form.get('assigned_to', '')
        specifications = request.form.get('specifications', '')

        # Определяем организацию
        org_id = require_org(request.form.get('organization_id', current_org_id), organizations)

        try:
            device = Device(
                name=name,
                model=model,
                type=device_type,
                serial_number=serial_number,
                mac_address=mac_address,
                ip_address=ip_address,
                location=location,
                status=status,
                assigned_to=assigned_to,
                specifications=specifications,
                organization_id=org_id
            )
            db.session.add(device)
            db.session.commit()
            flash('Устройство успешно добавлено!', 'success')
            logger.info(f"Устройство добавлено: {device.name}, организация_id={org_id}")
            return redirect(url_for('devices.devices'))
        except Exception as e:  # noqa: BLE001 - Preserve rollback on any write failure.
            db.session.rollback()
            flash(f'Ошибка при добавлении устройства: {e!s}', 'error')
            logger.error(f"Ошибка добавления устройства: {e!s}")

    return render_template('devices/add_device.html', organizations=organizations, current_org_id=current_org_id)

@bluprint_devices_routes.route('/edit_device/<int:device_id>', methods=['GET', 'POST'])
@permissions_required([Permissions.devices_manage])
def edit_device(device_id):
    query = scoped_devices().filter(Device.id == device_id)
    device = (query.with_for_update() if request.method == 'POST' else query).first_or_404()
    tracked = is_tracked(device.id)
    organizations = organizations_for_user()

    if request.method == 'POST':
        org_id = require_org(request.form.get('organization_id', device.organization_id), organizations)
        if tracked and (org_id != device.organization_id or any(
                key in request.form and request.form[key] != (getattr(device, key) or '')
                for key in ('location', 'status', 'assigned_to'))):
            abort(409, description='Для изменения состояния устройства используйте склад.')
        if (org_id != device.organization_id or request.form.get('type') != device.type) and (
                PrinterEvent.query.filter_by(device_id=device.id).first()):
            abort(409, description='У принтера есть история обслуживания. Сохраните организацию и тип устройства.')
        if org_id != device.organization_id and device.equipment:
            abort(409, description='Перед переносом устройства удалите привязанное оборудование.')
        if org_id != device.organization_id and db.session.get(DeviceMonitor, device.id):
            abort(409, description='Перед переносом устройства отключите мониторинг доступности.')
        device.name = request.form['name']
        device.model = request.form.get('model', '')
        device.type = request.form['type']
        device.serial_number = request.form.get('serial_number', '').strip() or None
        device.mac_address = request.form.get('mac_address', '')
        device.ip_address = request.form.get('ip_address', '')
        if not tracked:
            device.location = request.form['location']
            device.status = request.form['status']
            device.assigned_to = request.form.get('assigned_to', '')
        device.specifications = request.form.get('specifications', '')

        
        device.organization_id = org_id

        try:
            db.session.commit()
            flash('Устройство успешно обновлено!', 'success')
            logger.info(f"Устройство обновлено: id={device.id}, name={device.name}")
            return redirect(url_for('devices.devices'))
        except Exception as e:  # noqa: BLE001 - Preserve rollback on any write failure.
            db.session.rollback()
            flash(f'Ошибка при обновлении устройства: {e!s}', 'error')
            logger.error(f"Ошибка обновления устройства id={device.id}: {e!s}")

    return render_template('devices/edit_device.html', device=device, organizations=organizations, tracked=tracked)

@bluprint_devices_routes.post('/delete_device/<int:device_id>')
@permissions_required([Permissions.devices_manage])
def delete_device(device_id):
    device = scoped_devices().filter(Device.id == device_id).with_for_update().first_or_404()
    if is_tracked(device.id) or PrinterEvent.query.filter_by(device_id=device.id).first():
        abort(409, description='Устройство имеет складскую историю. Для снятия с учёта оформите списание.')
    try:
        db.session.delete(device)
        db.session.commit()
        flash('Устройство успешно удалено!', 'success')
        logger.info(f"Устройство удалено: id={device.id}, name={device.name}")
    except Exception as e:  # noqa: BLE001 - Preserve rollback on any write failure.
        db.session.rollback()
        flash(f'Ошибка при удалении устройства: {e!s}', 'error')
        logger.error(f"Ошибка удаления устройства id={device.id}: {e!s}")
    return redirect(url_for('devices.devices'))

@bluprint_devices_routes.route('/search')
@permissions_required([Permissions.devices_read])
def search():
    return redirect(url_for('devices.devices', **request.args), code=302)

def vault_access():
    return Permissions.password_manager_read in get_current_user_permissions() and is_module_enabled('password_manager')


def equipment_entries(device):
    return visible_entries(get_current_user()).filter(PasswordFolder.organization_id == device.organization_id)


def ensure_equipment_csrf():
    if not session.get('equipment_connect_csrf'):
        session['equipment_connect_csrf'] = secrets.token_urlsafe(32)


def require_equipment_csrf():
    expected = session.get('equipment_connect_csrf', '')
    supplied = request.form.get('csrf_token', '')
    if not expected or not supplied or not supplied.isascii() or not hmac.compare_digest(expected, supplied):
        abort(400, description='Недействительный токен формы. Обновите страницу и повторите попытку.')


def equipment_context(device, *, card=False):
    perms = get_current_user_permissions()
    ensure_equipment_csrf()
    entries = []
    allowed = bool(device.organization_id and vault_access())
    if allowed:
        query = equipment_entries(device)
        if card:
            query = query.filter(PasswordEntry.id.in_([item.entry_id for item in device.equipment if item.entry_id]))
        entries = query.with_entities(PasswordEntry.id, PasswordEntry.name, PasswordEntry.username).order_by(PasswordEntry.name).all()
    gateway_error = None
    try:
        gateway_settings()
    except ValueError as exc:
        gateway_error = str(exc)
    endpoints = {}
    for item in device.equipment:
        if item.kind.strip().lower() in PORTS:
            try:
                endpoints[item.id] = connection_summary(item, device)
            except ValueError as exc:
                endpoints[item.id] = {"error": str(exc)}
    return {
        "entries": entries,
        "by_id": {e.id: e for e in entries},
        "endpoints": endpoints,
        "gateway_error": gateway_error,
        "ports": PORTS,
        "vault_access": allowed,
        "manage_equipment": Permissions.devices_manage in perms,
        "can_connect": allowed and Permissions.devices_read in perms,
    }


@bluprint_devices_routes.get('/devices/<int:device_id>/equipment')
@permissions_required([Permissions.devices_read, Permissions.devices_manage])
def equipment(device_id):
    device = scoped_devices().filter(Device.id == device_id).first_or_404()
    return render_template('devices/equipment.html', device=device, **equipment_context(device))


@bluprint_devices_routes.post('/devices/<int:device_id>/equipment')
@permissions_required([Permissions.devices_manage])
def add_equipment(device_id):
    require_equipment_csrf()
    device = scoped_devices().filter(Device.id == device_id).first_or_404()
    kind, name, address = (request.form.get(k, '').strip() for k in ('kind', 'name', 'address'))
    if not device.organization_id or not 0 < len(kind) <= 80 or not 0 < len(name) <= 200 or len(address) > 255:
        abort(400)
    port = request.form.get('port', '').strip()
    identity = request.form.get('server_identity', '').strip()
    protocol = kind.lower()
    if protocol in PORTS:
        try:
            host, number = target(address or device.ip_address, port, protocol)
            identity_options(protocol, identity)
        except ValueError as exc:
            abort(400, description=str(exc))
        if address:
            port = number if port or number != PORTS[protocol] else None
            address = host
        else:
            port = number if port else None
        kind = protocol.upper()
    elif port or identity:
        abort(400, description='Порт доступен только для SSH, RDP и VNC.')
    entry_id = request.form.get('entry_id')
    if entry_id:
        if not vault_access():
            abort(403)
        if not entry_id.isascii() or not entry_id.isdigit() or len(entry_id) > 10:
            abort(400)
    if entry_id:
        entry_id = equipment_entries(device).filter(PasswordEntry.id == int(entry_id)).first_or_404().id
    else:
        entry_id = None
    db.session.add(DeviceEquipment(device=device, kind=kind, name=name, address=address,
                                   port=port or None, server_identity=identity or None, entry_id=entry_id))
    db.session.commit()
    return redirect(url_for('devices.equipment', device_id=device.id))


@bluprint_devices_routes.post('/devices/<int:device_id>/equipment/<int:item_id>/delete')
@permissions_required([Permissions.devices_manage])
def remove_equipment(device_id, item_id):
    require_equipment_csrf()
    device = scoped_devices().filter(Device.id == device_id).first_or_404()
    item = DeviceEquipment.query.filter_by(device_id=device.id, id=item_id).first_or_404()
    db.session.delete(item)
    db.session.commit()
    return redirect(url_for('devices.equipment', device_id=device.id))


def encrypt_guacamole_payload(payload, secret_hex):
    """Return Guacamole JSON-auth ciphertext (HMAC-SHA256 + AES-128-CBC)."""
    if not isinstance(secret_hex, str) or not re.fullmatch(r'[0-9a-fA-F]{32}', secret_hex):
        raise ValueError('Некорректный GUACAMOLE_JSON_SECRET_KEY')
    key = bytes.fromhex(secret_hex)
    plaintext = json.dumps(payload, separators=(',', ':'), ensure_ascii=False).encode('utf-8')
    signed = hmac.new(key, plaintext, hashlib.sha256).digest() + plaintext
    padder = padding.PKCS7(algorithms.AES.block_size).padder()
    padded = padder.update(signed) + padder.finalize()
    encryptor = Cipher(algorithms.AES(key), modes.CBC(bytes(16))).encryptor()
    ciphertext = encryptor.update(padded) + encryptor.finalize()
    return base64.b64encode(ciphertext).decode('ascii')


@bluprint_devices_routes.post('/devices/<int:device_id>/equipment/<int:item_id>/connect')
@permissions_required([Permissions.devices_read])
def connect_equipment(device_id, item_id):
    user = get_current_user()
    require_equipment_csrf()
    if not vault_access():
        abort(403)
    device = scoped_devices().filter(Device.id == device_id).first_or_404()
    if not device.organization_id:
        abort(404)
    item = DeviceEquipment.query.filter_by(device_id=device.id, id=item_id).first_or_404()
    entry = equipment_entries(device).filter(PasswordEntry.id == item.entry_id).first_or_404()

    try:
        public_url, secret = gateway_settings()
    except ValueError as exc:
        abort(503, description=str(exc))
    try:
        protocol, parameters = connection_parameters(item, device)
    except ValueError as exc:
        abort(400, description=str(exc))

    try:
        if entry.username:
            parameters['username'] = entry.username
            if protocol == 'rdp' and '\\' in entry.username:
                parameters['domain'], parameters['username'] = entry.username.split('\\', 1)
        password = decrypt_password(entry.password_encrypted)
        if password:
            parameters['password'] = password
        payload = {
            'username': f'it-inventory-{user.id}',
            'expires': int((time.time() + 60) * 1000),
            # Guacamole 1.6 uses browser btoa() on this identifier, including the connection name.
            'connections': {f'IT-{device.id:06d} {protocol.upper()} #{item.id}': {
                'protocol': protocol, 'parameters': parameters,
            }},
        }
        encrypted = encrypt_guacamole_payload(payload, secret)
    except ValueError:
        current_app.logger.exception('Failed to prepare Guacamole credentials for equipment %s', item.id)
        abort(503, description='Не удалось подготовить безопасную конфигурацию подключения.')

    db.session.add(VaultReadEvent(user_id=user.id, entry_id=entry.id))
    db.session.commit()
    response = redirect(f'{public_url}?{urlencode({"data": encrypted})}', code=303)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


@bluprint_devices_routes.get('/devices/connections')
@permissions_required([Permissions.devices_read])
def connections():
    protocol = request.args.get('protocol', '').lower()
    if protocol and protocol not in PORTS:
        abort(400)
    term = request.args.get('q', '').strip()[:100]
    kinds = func.lower(func.trim(DeviceEquipment.kind))
    query = DeviceEquipment.query.join(Device).filter(
        Device.id.in_(selected_devices().with_entities(Device.id).statement),
        kinds.in_([protocol] if protocol else list(PORTS)),
    )
    if term:
        query = search_devices(query, term, extra_columns=(DeviceEquipment.name, DeviceEquipment.address))
    page = query.options(contains_eager(DeviceEquipment.device).joinedload(Device.organization)).order_by(
        Device.name, DeviceEquipment.id).paginate(
        page=max(1, request.args.get('page', 1, type=int)), per_page=30, error_out=False)

    ensure_equipment_csrf()
    available = set()
    error = None
    if vault_access():
        ids = [item.entry_id for item in page.items if item.entry_id]
        available = set(visible_entries(get_current_user()).filter(PasswordEntry.id.in_(ids)).with_entities(
            PasswordEntry.id, PasswordFolder.organization_id).all())
        try:
            gateway_settings()
        except ValueError as exc:
            error = str(exc)
    else:
        error = 'Для запуска сеанса нужен доступ к менеджеру паролей.'
    rows = []
    for item in page.items:
        device = item.device
        try:
            summary = connection_summary(item, device)
        except ValueError as exc:
            summary = {"error": str(exc)}
        ready = bool(device.organization_id and (item.entry_id, device.organization_id) in available)
        rows.append((item, summary, ready))
    return render_template('devices/connections.html', rows=rows, page=page, term=term,
                           protocol=protocol, protocols=PORTS, error=error,
                           manage=Permissions.devices_manage in get_current_user_permissions())
