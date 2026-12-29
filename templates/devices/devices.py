import base64
import hashlib
import hmac
import json
import re
import time
from urllib.parse import urlencode, urlsplit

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
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import contains_eager, joinedload

from logger import logger
from models import (
    SITE_LINKS,
    Device,
    DeviceEquipment,
    DeviceMonitor,
    Organization,
    PasswordEntry,
    PasswordFolder,
    PrinterEvent,
    RemoteAccessEvent,
    Site,
    User,
    VaultReadEvent,
)
from templates.auth.session_security import browser_csrf_token
from templates.base.database_helper import db
from templates.base.list_pagination import list_page
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import (
    ALL_ORGANIZATIONS,
    filter_by_organization,
    get_user_visible_organizations,
    selected_organization_scope,
)
from templates.base.requirements import (
    get_current_user,
    get_current_user_permissions,
    permissions_required,
)
from templates.devices.bulk import list_values, register_bulk_routes
from templates.devices.diagnostics import (
    LABELS,
    allowed_networks,
    latest_checks,
    probe_tcp,
    rate_limited,
    record_event,
)
from templates.devices.remote import (
    MAX_LAUNCH_URL,
    PORTS,
    connection_parameters,
    connection_summary,
    credential_parameters,
    form_options,
    gateway_settings,
    identity_options,
    profile_version,
    target,
)
from templates.devices.remote_networks import (
    NETWORK_ERRORS,
    can_manage_networks,
    launch_readiness,
    register_network_routes,
    resolve_launch_target,
)
from templates.password_manager.access import visible_entries
from templates.password_manager.crypto import decrypt_password
from templates.roles.permissions import Permissions
from templates.sites.scope import sites_for_records, visible_sites
from templates.warehouse.scope import is_tracked, tracked_ids

bluprint_devices_routes = Blueprint("devices", __name__)
register_network_routes(bluprint_devices_routes)
register_bulk_routes(bluprint_devices_routes)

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


def can_search_linked_sites():
    return (Permissions.sites_read in get_current_user_permissions()
            and is_module_enabled('sites'))


def _linked_site_search(term):
    """Only active, visible, same-organization links may match a device."""
    table = SITE_LINKS['devices']
    return visible_sites().join(table, table.c.site_id == Site.id).filter(
        Site.archived.is_(False),
        table.c.resource_id == Device.id,
        Site.organization_id == Device.organization_id,
        or_(*(column.icontains(term, autoescape=True)
              for column in (Site.name, Site.city, Site.address))),
    ).correlate(Device).exists()


def search_devices(query, term, *, extra_columns=(), extra_filters=(), include_sites=False):
    filters = [column.icontains(term, autoescape=True) for column in (
        Device.name, Device.model, Device.serial_number, Device.assigned_to,
        Device.ip_address, Device.location, Device.type, Device.mac_address, *extra_columns,
    )]
    filters.extend(extra_filters)
    if include_sites and can_search_linked_sites():
        filters.append(_linked_site_search(term))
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
    selected_organization_scope()  # Match the card and site scopes; reject stale selections.
    query = selected_devices()
    if search_query:
        query = search_devices(query, search_query, include_sites=True)
    if status_filter:
        query = query.filter(Device.status == status_filter)
    if type_filter:
        query = query.filter(Device.type == type_filter)

    pagination = list_page(query.options(joinedload(Device.organization)).order_by(Device.name, Device.id))
    perms = get_current_user_permissions()
    return render_template(
        'devices/devices.html', devices=pagination.items, pagination=pagination,
        search_query=search_query, status_filter=status_filter, type_filter=type_filter,
        site_search_available=can_search_linked_sites(),
        statuses=[row[0] for row in selected_devices().with_entities(Device.status).distinct().order_by(Device.status).all() if row[0]],
        device_types=[row[0] for row in selected_devices().with_entities(Device.type).distinct().order_by(Device.type).all() if row[0]],
        sites_by_record=sites_for_records('devices', pagination.items),
        tracked_ids=tracked_ids(pagination.items),
        can_manage=Permissions.devices_manage in perms, bulk=list_values(pagination.items),
    )

@bluprint_devices_routes.get('/devices/<int:device_id>/card')
@permissions_required([Permissions.devices_read])
def card(device_id):
    if not is_module_enabled('devices'):
        abort(404)
    selected_organization_scope()  # Reject stale or unauthorized organization selections.
    device = selected_devices().filter(Device.id == device_id).first_or_404()
    # Import locally; the card composes modules which import device helpers.
    from templates.devices.device_card import render_device_card
    return render_device_card(device)


def _device_submitted(org_id, device=None, *, tracked=False):
    # Keep only values belonging to this submitted form. Never query a
    # conflicting record, and do not echo tampered disabled warehouse fields.
    values = {key: request.form.get(key, '') for key in (
        'name', 'model', 'type', 'serial_number', 'mac_address', 'ip_address',
        'location', 'status', 'assigned_to', 'specifications',
    )}
    if tracked and device is not None:
        for key in ('location', 'status', 'assigned_to'):
            values[key] = getattr(device, key) or ''
    values['organization_id'] = org_id
    return values


def _device_write_failure(error):
    # Database exceptions include statements/parameters and may contain
    # confidential inventory fields. Do not send or log their string form.
    db.session.rollback()
    logger.warning('Не удалось сохранить устройство (%s)', type(error).__name__)
    if isinstance(error, IntegrityError):
        return (('Не удалось сохранить устройство. Проверьте серийный номер и обязательные поля. '
                'Введённые данные оставлены в форме.'), 409)
    return (('Не удалось сохранить устройство. Повторите попытку позже. '
            'Введённые данные оставлены в форме.'), 503)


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
        submitted = _device_submitted(org_id)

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
            message, status_code = _device_write_failure(e)
            return render_template('devices/add_device.html', organizations=organizations_for_user(),
                                   current_org_id=org_id, submitted=submitted,
                                   form_error=message), status_code

    return render_template('devices/add_device.html', organizations=organizations, current_org_id=current_org_id,
                           submitted={})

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
        submitted = _device_submitted(org_id, device, tracked=tracked)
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
            message, status_code = _device_write_failure(e)
            # Recheck the authorized device after rollback before rendering.
            device = scoped_devices().filter(Device.id == device_id).first_or_404()
            return render_template('devices/edit_device.html', device=device,
                                   organizations=organizations_for_user(), tracked=is_tracked(device.id),
                                   submitted=submitted, form_error=message), status_code

    return render_template('devices/edit_device.html', device=device, organizations=organizations, tracked=tracked,
                           submitted={})

@bluprint_devices_routes.post('/delete_device/<int:device_id>')
@permissions_required([Permissions.devices_manage])
def delete_device(device_id):
    device = scoped_devices().filter(Device.id == device_id).with_for_update().first_or_404()
    if is_tracked(device.id) or PrinterEvent.query.filter_by(device_id=device.id).first():
        abort(409, description='Устройство имеет складскую историю. Для снятия с учёта оформите списание.')
    from templates.cmdb.protection import source_in_use
    if source_in_use('device', [device.id]):
        abort(409, description='Устройство связано с CMDB. Сначала удалите связи и элемент карты.')
    try:
        db.session.delete(device)
        db.session.commit()
        flash('Устройство успешно удалено!', 'success')
        logger.info(f"Устройство удалено: id={device.id}, name={device.name}")
    except IntegrityError:
        db.session.rollback()
        abort(409, description='Устройство связано с другими записями.')
    except Exception:  # noqa: BLE001 - Preserve rollback on any write failure.
        db.session.rollback()
        flash('Не удалось удалить устройство.', 'error')
        logger.warning('Ошибка удаления устройства')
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
    # Match the global same-origin fallback for browsers omitting Referer/Origin.
    session['equipment_connect_csrf'] = browser_csrf_token()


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
    gateway_error, gateway_url = None, None
    try:
        gateway_url, _ = gateway_settings()
    except ValueError as exc:
        gateway_error = str(exc)
    endpoints = {}
    for item in device.equipment:
        if item.kind.strip().lower() in PORTS:
            try:
                endpoints[item.id] = connection_summary(item, device)
                endpoints[item.id]['launch_error'] = launch_readiness(endpoints[item.id]['hostname'], device.organization_id)
            except ValueError as exc:
                endpoints[item.id] = {"error": str(exc)}
    by_id = {e.id: e for e in entries}
    checks = latest_checks(
        [item.id for item in device.equipment if item.id in endpoints and item.entry_id in by_id],
        [device.organization_id],
    ) if allowed else {}
    return {
        "diagnostic_checks": checks,
        "diagnostic_config_error": allowed_networks(device.organization_id)[1] if device.organization_id else "network_unconfigured",
        "can_manage_networks": can_manage_networks(),
        "diagnostic_labels": LABELS,
        "entries": entries,
        "by_id": by_id,
        "endpoints": endpoints,
        "gateway_error": gateway_error,
        "gateway_url": gateway_url if allowed else None,
        "ports": PORTS,
        "vault_access": allowed,
        "manage_equipment": Permissions.devices_manage in perms,
        "can_view_connections": allowed and Permissions.devices_read in perms,
        "can_connect": allowed and {Permissions.devices_read, Permissions.remote_connect}.issubset(perms),
        "can_diagnose": allowed and {Permissions.devices_read, Permissions.devices_manage,
                                     Permissions.remote_diagnose}.issubset(perms),
    }


@bluprint_devices_routes.get('/devices/<int:device_id>/equipment')
@permissions_required([Permissions.devices_read, Permissions.devices_manage])
def equipment(device_id):
    device = scoped_devices().filter(Device.id == device_id).first_or_404()
    context = equipment_context(device)
    prefill = {}
    if 'start_protocol' in request.args or 'source_equipment' in request.args:
        if not context['manage_equipment'] or not context['vault_access']:
            abort(403)
        protocol = request.args.get('start_protocol', 'ssh').lower()
        if protocol not in PORTS:
            abort(400)
        prefill['kind'] = protocol
        if 'source_equipment' in request.args:
            source_id = request.args.get('source_equipment', type=int)
            if source_id is None:
                abort(400)
            source = DeviceEquipment.query.filter_by(device_id=device.id, id=source_id).first_or_404()
            if source.kind.strip().lower() in PORTS:
                abort(400, description='Выберите отдельное оборудование для создания профиля.')
            # The operator explicitly picked a link. Copy only its safe host;
            # never guess the port or reuse a credential outside its ACL.
            hostname = safe_source_hostname(source.address)
            if hostname:
                prefill['address'] = hostname
            if source.entry_id in context['by_id']:
                prefill['entry_id'] = source.entry_id
                if not prefill.get('address') and not device.ip_address:
                    entry_url = equipment_entries(device).filter(PasswordEntry.id == source.entry_id).with_entities(
                        PasswordEntry.url).scalar()
                    hostname = safe_source_hostname(entry_url)
                    if hostname:
                        prefill['address'] = hostname
            prefill['name'] = source.name
    return render_template('devices/equipment.html', device=device, prefill=prefill, **context)


def equipment_values(device, form, *, remote_only=False):
    """Validate form data once for new and existing equipment profiles."""
    kind, name, address = (form.get(k, '').strip() for k in ('kind', 'name', 'address'))
    if not device.organization_id or not 0 < len(kind) <= 80 or not 0 < len(name) <= 200 or len(address) > 255:
        abort(400, description='Укажите название, тип и организацию устройства.')
    port = form.get('port', '').strip()
    identity = form.get('server_identity', '').strip()
    protocol = kind.lower()
    options = None
    if protocol in PORTS:
        try:
            host, number = target(address or device.ip_address, port, protocol)
            pinned = identity_options(protocol, identity)
            options = form_options(protocol, form)
        except ValueError as exc:
            abort(400, description=str(exc))
        # Blank address follows a future change to the inventory device IP.
        # If the inventory address embeds a port it remains authoritative.
        if address:
            port = number if port or number != PORTS[protocol] else None
            address = host
        else:
            port = number if port else None
        identity = pinned.get('host-key') or pinned.get('cert-fingerprints')
        kind = protocol.upper()
    elif remote_only or port or identity or any(k.startswith('opt_') and form.get(k) for k in form):
        abort(400, description='Параметры подключения доступны только для SSH, RDP и VNC.')
    entry_id = form.get('entry_id')
    if entry_id == 'none':
        entry_id = None
    if entry_id:
        if not vault_access():
            abort(403)
        if not entry_id.isascii() or not entry_id.isdigit() or len(entry_id) > 10:
            abort(400)
        entry_id = equipment_entries(device).filter(PasswordEntry.id == int(entry_id)).first_or_404().id
    else:
        entry_id = None
    return {'kind': kind, 'name': name, 'address': address, 'port': port or None,
            'server_identity': identity or None, 'entry_id': entry_id, 'remote_options': options}


def require_profile_version(item, device):
    submitted = request.form.get('profile_version', '')
    expected = profile_version(item, device)
    if len(submitted) != 64 or not submitted.isascii() or not hmac.compare_digest(expected, submitted):
        abort(409, description='Подключение изменилось или форма устарела. Обновите страницу и повторите попытку.')


@bluprint_devices_routes.post('/devices/<int:device_id>/equipment')
@permissions_required([Permissions.devices_manage])
def add_equipment(device_id):
    require_equipment_csrf()
    device = scoped_devices().filter(Device.id == device_id).with_for_update().first_or_404()
    # Generic equipment can still be registered without a credential.
    db.session.add(DeviceEquipment(device=device, **equipment_values(device, request.form)))
    db.session.commit()
    return redirect(url_for('devices.equipment', device_id=device.id))


@bluprint_devices_routes.route('/devices/<int:device_id>/equipment/<int:item_id>/edit', methods=['GET', 'POST'])
@permissions_required([Permissions.devices_manage])
def edit_equipment(device_id, item_id):
    if not vault_access():
        abort(403)
    device_query = scoped_devices().filter(Device.id == device_id)
    if request.method == 'POST':
        require_equipment_csrf()
        device_query = device_query.with_for_update()
    device = device_query.first_or_404()
    query = DeviceEquipment.query.filter_by(device_id=device.id, id=item_id)
    item = (query.with_for_update() if request.method == 'POST' else query).first_or_404()
    if not device.organization_id or item.kind.strip().lower() not in PORTS:
        abort(404)
    if request.method == 'POST':
        require_profile_version(item, device)
        for key, value in equipment_values(device, request.form, remote_only=True).items():
            setattr(item, key, value)
        db.session.commit()
        flash('Подключение обновлено', 'success')
        return redirect(url_for('devices.equipment', device_id=device.id, _anchor='remote'))
    context = equipment_context(device)
    return render_template('devices/edit_connection.html', device=device, item=item,
                           profile_token=profile_version(item, device), **context)


@bluprint_devices_routes.post('/devices/<int:device_id>/equipment/<int:item_id>/delete')
@permissions_required([Permissions.devices_manage])
def remove_equipment(device_id, item_id):
    require_equipment_csrf()
    device = scoped_devices().filter(Device.id == device_id).with_for_update().first_or_404()
    item = DeviceEquipment.query.filter_by(device_id=device.id, id=item_id).with_for_update().first_or_404()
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


def guacamole_client_url(public_url, connection_name, encrypted):
    """Guacamole 1.6 client identifier: connection name, type c, source json.

    Its AngularJS route consumes fragment query parameters. Explicitly override
    the browser's cached token: JSON auth does not update the old connection
    directory on token refresh, and that directory disappears after expiration.
    Keep the signed ciphertext in the fragment so it is not in the HTTP GET.
    """
    identifier = base64.urlsafe_b64encode(
        f'{connection_name}\0c\0json'.encode('ascii'),
    ).decode('ascii').rstrip('=')
    params = urlencode({'data': encrypted, 'token': ''})
    return f'{public_url}#/client/{identifier}?{params}'


@bluprint_devices_routes.post('/devices/<int:device_id>/equipment/<int:item_id>/connect')
@permissions_required([Permissions.devices_read])
@permissions_required([Permissions.remote_connect])
def connect_equipment(device_id, item_id):
    user = get_current_user()
    require_equipment_csrf()
    if not vault_access():
        abort(403)
    device = scoped_devices().filter(Device.id == device_id).with_for_update().first_or_404()
    if not device.organization_id:
        abort(404)
    item = DeviceEquipment.query.filter_by(device_id=device.id, id=item_id).with_for_update().first_or_404()
    entry = equipment_entries(device).filter(PasswordEntry.id == item.entry_id).with_for_update().first_or_404()

    try:
        public_url, secret = gateway_settings()
    except ValueError as exc:
        abort(503, description=str(exc))
    try:
        protocol, parameters = connection_parameters(item, device)
    except ValueError as exc:
        abort(400, description=str(exc))

    require_profile_version(item, device)
    endpoint = connection_summary(item, device)

    def launch_error(outcome, status, description):
        record_event(user, device, endpoint, 'launch', outcome)
        db.session.commit()
        abort(status, description=description)

    # Serialize allowlist edits against issuance of short-lived gateway grants.
    db.session.query(Organization.id).filter_by(id=device.organization_id).with_for_update().one()
    approved_host, network_error = resolve_launch_target(parameters['hostname'], device.organization_id)
    if network_error:
        launch_error(network_error, 503 if network_error in ('network_unconfigured', 'network_invalid') else 403,
                     NETWORK_ERRORS[network_error])
    parameters['hostname'] = approved_host
    try:
        secret_value = decrypt_password(entry.password_encrypted)
    except ValueError:
        current_app.logger.warning('Vault decryption unavailable for equipment %s', item.id)
        launch_error('credential_unavailable', 503, 'Не удалось открыть учётные данные. Проверьте ключ хранилища.')
    try:
        parameters.update(credential_parameters(protocol, item.remote_options, entry.username, secret_value))
    except ValueError as exc:
        launch_error('credential_invalid', 400, str(exc))
    try:
        # ASCII identifier is both the JSON connection's name and route key.
        connection_name = f'IT-{device.id:06d} {protocol.upper()} #{item.id}'
        payload = {
            'username': f'it-inventory-{user.id}',
            'expires': int((time.time() + 60) * 1000),
            # Guacamole 1.6 uses browser btoa() on this identifier, including the connection name.
            'connections': {connection_name: {
                'protocol': protocol, 'parameters': parameters,
            }},
        }
        encrypted = encrypt_guacamole_payload(payload, secret)
    except ValueError:
        current_app.logger.warning('Failed to prepare Guacamole credentials for equipment %s', item.id)
        launch_error('launch_failed', 503, 'Не удалось подготовить безопасную конфигурацию подключения.')

    location = guacamole_client_url(public_url, connection_name, encrypted)
    if len(location.encode('utf-8')) > MAX_LAUNCH_URL:
        launch_error('launch_failed', 400, 'Конфигурация слишком велика для безопасного запуска по ссылке Guacamole. '
                     'Проверьте размер SSH-ключа или настройте сеанс непосредственно на шлюзе.')
    db.session.add(VaultReadEvent(user_id=user.id, entry_id=entry.id))
    record_event(user, device, {**endpoint, 'hostname': approved_host}, 'launch', 'launch_issued')
    db.session.commit()
    response = redirect(location, code=303)
    response.headers['Cache-Control'] = 'no-store'
    response.headers['Referrer-Policy'] = 'no-referrer'
    return response


@bluprint_devices_routes.post('/devices/<int:device_id>/equipment/<int:item_id>/diagnose')
@permissions_required([Permissions.devices_manage])
@permissions_required([Permissions.devices_read])
@permissions_required([Permissions.remote_diagnose])
def diagnose_equipment(device_id, item_id):
    require_equipment_csrf()
    if not vault_access():
        abort(403)
    user = get_current_user()
    # Serialize checks per actor across profiles. NO KEY UPDATE is compatible
    # with foreign-key references from independent application transactions.
    db.session.query(User.id).filter(User.id == user.id).with_for_update(key_share=True).one()
    device = scoped_devices().filter(Device.id == device_id).with_for_update().first_or_404()
    if not device.organization_id:
        abort(404)
    item = DeviceEquipment.query.filter_by(device_id=device.id, id=item_id).with_for_update().first_or_404()
    # Enforce the same credential ACL as launch but don't load or decrypt secrets.
    equipment_entries(device).filter(PasswordEntry.id == item.entry_id).with_entities(
        PasswordEntry.id).with_for_update().first_or_404()
    require_profile_version(item, device)
    try:
        endpoint = connection_summary(item, device)
    except ValueError as exc:
        abort(400, description=str(exc))
    if rate_limited(user.id, item.id):
        flash('Подождите 15 секунд перед повторной проверкой. Не более 10 проверок в минуту.', 'warning')
    else:
        db.session.query(Organization.id).filter_by(id=device.organization_id).with_for_update().one()
        outcome, duration = probe_tcp(endpoint['hostname'], int(endpoint['port']), device.organization_id)
        record_event(user, device, endpoint, 'diagnostic', outcome, duration)
        db.session.commit()
        flash(LABELS[outcome], 'success' if outcome == 'tcp_open' else 'warning')
    # Never accept an arbitrary return URL or probe target from a request.
    endpoint_name = 'devices.card' if request.form.get('return_to_card') == '1' else 'devices.equipment'
    return redirect(url_for(endpoint_name, device_id=device.id, _anchor=f'profile-{item.id}'), code=303)


@bluprint_devices_routes.get('/devices/connections/history')
@permissions_required([Permissions.devices_read])
def connection_history():
    if not vault_access():
        abort(403)
    user = get_current_user()
    organizations = organizations_for_user()
    names = {org.id: org.name for org in organizations}
    query = RemoteAccessEvent.query.filter(RemoteAccessEvent.organization_id.in_(names))
    audit = Permissions.audit_view in get_current_user_permissions()
    if not audit:
        query = query.filter(RemoteAccessEvent.actor_id == user.id)
    org_id = request.args.get('organization', '')
    if org_id:
        if org_id not in {str(i) for i in names}:
            abort(403)
        query = query.filter(RemoteAccessEvent.organization_id == int(org_id))
    kind = request.args.get('kind', '')
    if kind:
        if kind not in ('launch', 'diagnostic'):
            abort(400)
        query = query.filter(RemoteAccessEvent.kind == kind)
    protocol = request.args.get('protocol', '').lower()
    if protocol:
        if protocol not in PORTS:
            abort(400)
        query = query.filter(RemoteAccessEvent.protocol == protocol.upper())
    term = request.args.get('q', '').strip()[:100]
    if term:
        query = query.filter(or_(*[column.icontains(term, autoescape=True) for column in (
            RemoteAccessEvent.device_name, RemoteAccessEvent.profile_name, RemoteAccessEvent.hostname,
            RemoteAccessEvent.actor,
        )]))
    page = query.order_by(RemoteAccessEvent.created_at.desc(), RemoteAccessEvent.id.desc()).paginate(
        page=max(1, request.args.get('page', 1, type=int)), per_page=30, error_out=False)
    return render_template('devices/connection_history.html', page=page, names=names, audit=audit,
                           labels=LABELS, org_id=org_id, kind=kind, protocol=protocol, term=term,
                           protocols=PORTS)


def safe_source_hostname(value):
    """Extract only a host from a reference, never run a command or copy a password.

    The operator must explicitly select an existing generic link. An inventory
    address takes precedence; a reference never changes a saved launch target.
    """
    raw = (value or '').strip()
    try:
        return target(raw, None, 'ssh')[0]
    except ValueError:
        pass
    # Common OpenSSH copy/paste formats, without arbitrary flags, shell quoting,
    # ProxyCommand, arguments or pipelines. The chosen profile owns the port.
    command = re.fullmatch(r'ssh[ \t]+(?:-p[ \t]+([0-9]{1,5})[ \t]+)?(?:[a-zA-Z0-9_.-]+@)?([^\s@]+)', raw)
    if command:
        try:
            host, _ = target(command.group(2), command.group(1), 'ssh')
            return host
        except ValueError:
            return None
    try:
        if any(c.isspace() for c in raw):
            return None
        parts = urlsplit(raw)
        if (parts.scheme in ('ssh', 'rdp', 'vnc', 'http', 'https') and parts.hostname
                and parts.password is None and (parts.username is None or parts.scheme == 'ssh')):
            # A URI port must at least be valid, even though we don't copy it.
            if parts.port == 0:
                return None
            if parts.scheme in ('ssh', 'rdp', 'vnc') and (parts.path not in ('', '/') or parts.query or parts.fragment):
                return None
            return target(parts.hostname, None, 'ssh')[0]
    except ValueError:
        pass
    return None


def vault_address_matches(term):
    """Match only linked vault URLs the operator is already allowed to view."""
    if not term or not vault_access():
        return ()
    visible = visible_entries(get_current_user()).filter(PasswordEntry.url.ilike(f'%{term}%')).with_entities(
        PasswordEntry.id.label('entry_id'), PasswordFolder.organization_id.label('organization_id')).subquery()
    matched = DeviceEquipment.query.join(Device).join(visible,
        (visible.c.entry_id == DeviceEquipment.entry_id) & (visible.c.organization_id == Device.organization_id)
    ).with_entities(DeviceEquipment.id).statement.correlate(None)
    return (DeviceEquipment.id.in_(matched),)


def connection_candidates(device_query, profile_query, term, show_unconfigured, vault_matches):

    """Find visible inventory devices even without a matching remote profile.

    A generic equipment link (camera/router/etc.) may hold the relevant IP
    and vault reference. It is not a remote connection until an operator
    explicitly chooses its protocol and saves a validated profile.
    """
    if not term and not show_unconfigured:
        return None, {}
    candidates = device_query
    if term:
        matching_devices = search_devices(device_query, term).with_entities(Device.id)
        matching_equipment = search_devices(
            DeviceEquipment.query.join(Device).filter(Device.id.in_(device_query.with_entities(Device.id).statement)),
            term, extra_columns=(DeviceEquipment.name, DeviceEquipment.address), extra_filters=vault_matches,
        ).with_entities(DeviceEquipment.device_id)
        candidates = candidates.filter(or_(Device.id.in_(matching_devices.statement),
                                           Device.id.in_(matching_equipment.statement)))
    candidates = candidates.filter(~Device.id.in_(profile_query.with_entities(DeviceEquipment.device_id).statement))
    page = candidates.order_by(Device.name, Device.id).paginate(
        page=max(1, request.args.get('candidate_page', 1, type=int)), per_page=30, error_out=False)
    sources = {}
    if not page.items:
        return page, sources
    devices = {d.id: d for d in page.items}
    linked = DeviceEquipment.query.filter(DeviceEquipment.device_id.in_(devices),
        ~func.lower(func.trim(DeviceEquipment.kind)).in_(list(PORTS))).order_by(DeviceEquipment.id).all()
    visible = {}
    if vault_access():
        visible = {(entry_id, org_id): url for entry_id, org_id, url in visible_entries(get_current_user()).filter(
            PasswordEntry.id.in_([item.entry_id for item in linked if item.entry_id])
        ).with_entities(PasswordEntry.id, PasswordFolder.organization_id, PasswordEntry.url).all()}
    for item in linked:
        device = devices[item.device_id]
        ready = (item.entry_id, device.organization_id) in visible
        url = visible.get((item.entry_id, device.organization_id))
        hostname = (safe_source_hostname(item.address) or safe_source_hostname(device.ip_address)
                    or safe_source_hostname(url))
        sources.setdefault(device.id, []).append({
            'id': item.id, 'name': item.name, 'hostname': hostname,
            'credential_ready': ready, 'match': bool(term and term.casefold() in
                      ((item.address or '') + ' ' + item.name + ' ' + (url or '')).casefold()),
        })
    for choices in sources.values():
        choices.sort(key=lambda item: (not item['match'], not item['credential_ready'], item['id']))
        del choices[5:]
    return page, sources


@bluprint_devices_routes.get('/devices/connections')
@permissions_required([Permissions.devices_read])
def connections():
    protocol = request.args.get('protocol', '').lower()
    if protocol and protocol not in PORTS:
        abort(400)
    scope = request.args.get('scope', 'selected')
    if scope not in ('selected', 'all'):
        abort(400)
    term = request.args.get('q', '').strip()[:100]
    show_unconfigured = request.args.get('unconfigured', '0') == '1'
    device_query = scoped_devices() if scope == 'all' else selected_devices()
    kinds = func.lower(func.trim(DeviceEquipment.kind))
    query = DeviceEquipment.query.join(Device).filter(
        Device.id.in_(device_query.with_entities(Device.id).statement),
        kinds.in_([protocol] if protocol else list(PORTS)),
    )
    matches = vault_address_matches(term)
    if term:
        query = search_devices(query, term, extra_columns=(DeviceEquipment.name, DeviceEquipment.address),
                               extra_filters=matches)
    candidates, sources = connection_candidates(device_query, query, term, show_unconfigured, matches)
    page = query.options(contains_eager(DeviceEquipment.device).joinedload(Device.organization)).order_by(
        Device.name, DeviceEquipment.id).paginate(
        page=max(1, request.args.get('page', 1, type=int)), per_page=30, error_out=False)

    ensure_equipment_csrf()
    available = {}
    error, gateway_url = None, None
    vault_ready = vault_access()
    perms = get_current_user_permissions()
    can_connect = Permissions.remote_connect in perms
    can_diagnose = {Permissions.devices_manage, Permissions.remote_diagnose}.issubset(perms)
    if vault_ready:
        ids = [item.entry_id for item in page.items if item.entry_id]
        available = {entry_id: org_id for entry_id, org_id in visible_entries(get_current_user())
                     .filter(PasswordEntry.id.in_(ids)).with_entities(
                         PasswordEntry.id, PasswordFolder.organization_id).all()}
        try:
            gateway_url, _ = gateway_settings()
        except ValueError as exc:
            error = str(exc)
    else:
        error = 'Для запуска сеанса нужен доступ к менеджеру паролей.'
    rows = []
    blocked = {}
    for item in page.items:
        device = item.device
        try:
            summary = connection_summary(item, device)
            summary['launch_error'] = launch_readiness(summary['hostname'], device.organization_id)
        except ValueError as exc:
            summary = {"error": str(exc)}
        # Explain the blocking condition without reading or revealing any
        # credential that the operator isn't already entitled to see.
        if not device.organization_id:
            reason = 'Устройству не назначена организация.'
        elif not vault_ready:
            reason = 'Нет доступа к менеджеру паролей.'
        elif not item.entry_id:
            reason = 'Не выбрана запись из хранилища. Откройте редактирование профиля.'
        elif item.entry_id not in available:
            reason = 'Нет доступа к привязанной учётной записи.'
        elif available[item.entry_id] is None:
            reason = 'Папке с учётной записью не назначена организация.'
        elif available[item.entry_id] != device.organization_id:
            reason = 'Организации устройства и папки паролей не совпадают.'
        else:
            reason = None
        ready = reason is None
        blocked[item.id] = (summary.get('error') or reason or error or summary.get('launch_error')
                            or (None if can_connect else 'Нет разрешения на запуск удалённого сеанса.'))
        rows.append((item, summary, ready))
    checks = latest_checks([item.id for item, _, ready in rows if ready],
                           [org.id for org in organizations_for_user()]) if vault_ready else {}
    return render_template('devices/connections.html', rows=rows, page=page, term=term,
                           diagnostic_checks=checks, diagnostic_config_errors={item.id: allowed_networks(item.device.organization_id)[1]
                               if item.device.organization_id else 'network_unconfigured' for item, _, _ in rows},
                           can_manage_networks=can_manage_networks(),
                           diagnostic_labels=LABELS, blocked=blocked,
                           protocol=protocol, protocols=PORTS, error=error, gateway_url=gateway_url,
                           candidates=candidates, sources=sources, scope=scope, show_unconfigured=show_unconfigured,
                           vault_ready=vault_ready, manage=Permissions.devices_manage in perms, can_diagnose=can_diagnose)
