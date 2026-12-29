"""Resolve links against the source module's current permissions on every read."""
from datetime import datetime
import time

from flask import abort, current_app, session
from sqlalchemy import or_, select

from models import (SITE_LINKS, Device, DeviceEquipment, Document, GuestWifi, PasswordEntry, PasswordFolder,
                    Provider, SoftwareCube, Todo, db)
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import ALL_ORGANIZATIONS
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.cubes.cubes import is_global_cube_admin, selected_cubes
from templates.devices.devices import ensure_equipment_csrf, scoped_devices, search_devices
from templates.devices.remote import PORTS, connection_summary, gateway_settings
from templates.devices.remote_networks import launch_readiness
from templates.guest_wifi.guest_wify import _visible_wifi_query
from templates.kkm.kkm_config import load_objects
from templates.kkm.kkm_service import GLOBAL_SETTINGS, STATUS_CACHE
from templates.password_manager.access import visible_entries
from templates.providers.providers import _visible_providers_query
from templates.roles.permissions import Permissions as P
from templates.todo.scope import selected_tasks
from templates.warehouse.scope import tracked_devices

SECTIONS = {
    'todo': ('Задачи', 'bi-check2-square', P.todo_read),
    'devices': ('Оборудование', 'bi-pc-display', P.devices_read),
    'providers': ('Провайдеры', 'bi-globe', P.providers_read),
    'guest_wifi': ('Гостевой Wi-Fi', 'bi-wifi', P.guest_wifi_read),
    'kkm': ('Кассы', 'bi-receipt', P.kkm_read),
    'cubes': ('Программы и лицензии', 'bi-box', P.cubes_read),
    'password_manager': ('Пароли', 'bi-key', P.password_manager_read),
    'documents': ('Документы и договоры', 'bi-file-earmark-text', P.documents_read),
}

# Only these fields are fetched for the passport and the picker. In particular,
# login credentials, licence keys and raw responses from KKM never go to Jinja.
FIELDS = {
    'devices': (Device.id, Device.name, Device.model, Device.serial_number, Device.ip_address,
                Device.mac_address, Device.status, Device.location),
    'providers': (Provider.id, Provider.name, Provider.service_type, Provider.contract_number,
                  Provider.object_location, Provider.phone, Provider.status, Provider.payment_date),
    'guest_wifi': (GuestWifi.id, GuestWifi.ssid, GuestWifi.city, GuestWifi.organization,
                   GuestWifi.status, GuestWifi.renewal_date),
    'cubes': (SoftwareCube.id, SoftwareCube.name, SoftwareCube.contract_number, SoftwareCube.object_location,
              SoftwareCube.status, SoftwareCube.renewal_date),
    'todo': (Todo.id, Todo.title, Todo.status, Todo.priority, Todo.start_date, Todo.due_date, Todo.is_completed),
    'password_manager': (PasswordEntry.id, PasswordEntry.name, PasswordFolder.name.label('folder_name')),
    'documents': (Document.id, Document.title, Document.document_number, Document.status, Document.valid_until),
}


def available(kind):
    if kind not in SECTIONS:
        return False
    permissions = get_current_user_permissions()
    if kind == 'documents':
        from templates.documents.documents import DOCUMENT_ACCESS
        return ('documents' in current_app.blueprints and is_module_enabled(kind)
                and bool(set(DOCUMENT_ACCESS).intersection(permissions)))
    if SECTIONS[kind][2] not in permissions or not is_module_enabled(kind):
        return False
    if kind == 'kkm':
        return P.organizations_manage_all in permissions
    if kind == 'cubes' and session.get('current_org_id') == ALL_ORGANIZATIONS:
        return is_global_cube_admin()
    return True


def source_query(site, kind):
    if kind == 'documents':
        from templates.documents.documents import visible_documents
        query = visible_documents(get_current_user()).filter(Document.organization_id == site.organization_id)
    elif kind == 'password_manager':
        query = visible_entries(get_current_user()).filter(PasswordFolder.organization_id == site.organization_id)
    else:
        source, model = {
            'devices': (scoped_devices, Device),
            'providers': (_visible_providers_query, Provider),
            'guest_wifi': (_visible_wifi_query, GuestWifi),
            'cubes': (selected_cubes, SoftwareCube),
            'todo': (selected_tasks, Todo),
        }[kind]
        query = source().filter(model.organization_id == site.organization_id)
    return query.with_entities(*FIELDS[kind])


def _kkm_objects():
    return {str(obj['id']): obj for obj in load_objects() if obj.get('id')}


def _kkm_row(key, obj):
    if not obj:
        return dict(id=key, name='Запись удалена из реестра ККМ', status='Нет данных', registers=[])
    cached = STATUS_CACHE.get(key, {})
    data = cached.get('data') or {}
    timestamp = cached.get('timestamp')
    row = dict(id=key, name=obj.get('name') or key, city=obj.get('city'), address=obj.get('address'),
               status='Нет данных', registers=[])
    if not timestamp or data.get('host') != obj.get('host'):
        return row
    row['checked'] = datetime.fromtimestamp(timestamp)
    if time.time() - timestamp >= GLOBAL_SETTINGS['poll_interval']:
        row['status'] = 'Данные устарели'
    elif data.get('online') is not None:
        row['status'] = 'На связи' if data['online'] else 'Нет связи'
        if data['online']:
            for device in data.get('devices') or []:
                if device.get('TypeDevice') == 'Фискальный регистратор':
                    row['registers'].append({
                        'number': device.get('KktNumber') or device.get('NumDevice'),
                        'problem': device.get('Status') == 2 or bool(device.get('Error')),
                    })
    return row


def linked_ids(site, kind):
    table = SITE_LINKS[kind]
    return select(table.c.resource_id).where(table.c.site_id == site.id)


def linked_rows(site, kind):
    if kind == 'kkm':
        objects = _kkm_objects()
        return [_kkm_row(key, objects.get(key)) for key in sorted(db.session.scalars(linked_ids(site, kind)))]
    key, name = FIELDS[kind][:2]
    query = source_query(site, kind).filter(key.in_(linked_ids(site, kind)))
    if kind == 'todo':
        query = query.order_by(Todo.is_completed, Todo.due_date.asc().nullslast())
    return query.order_by(name, key).all()


def site_connections(site, sections):
    """Load launchable connections for all visible devices in one query."""
    if (P.remote_connect not in get_current_user_permissions() or site.archived
            or 'password_manager' not in sections or 'devices' not in sections):
        return {}
    devices = {row.id: row for row in sections['devices']['rows']}
    if not devices:
        return {}
    try:
        gateway_settings()
    except ValueError:
        return {}

    entries = source_query(site, 'password_manager').with_entities(PasswordEntry.id)
    items = DeviceEquipment.query.filter(
        DeviceEquipment.device_id.in_(devices.keys()),
        DeviceEquipment.entry_id.in_(entries.statement),
    ).order_by(DeviceEquipment.name, DeviceEquipment.id)
    connections = {}
    for item in items:
        if item.kind.strip().lower() not in PORTS:
            continue
        try:
            endpoint = connection_summary(item, devices[item.device_id])
            endpoint['launch_error'] = launch_readiness(endpoint['hostname'], site.organization_id)
        except ValueError:
            # The equipment page displays the configuration error.
            continue
        connections.setdefault(item.device_id, []).append(endpoint)
    if connections:
        ensure_equipment_csrf()
    return connections


def candidates(site, kind, term, page, per_page=30):
    offset = (page - 1) * per_page
    if kind == 'kkm':
        linked = set(db.session.scalars(linked_ids(site, kind)))
        rows = [dict(id=key, name=obj.get('name') or key, city=obj.get('city'), address=obj.get('address'))
                for key, obj in _kkm_objects().items() if key not in linked]
        if term:
            rows = [row for row in rows if any(term.casefold() in str(v or '').casefold() for v in row.values())]
        return rows[offset:offset + per_page], len(rows) > offset + per_page

    key, name = FIELDS[kind][:2]
    query = source_query(site, kind).filter(key.not_in(linked_ids(site, kind)))
    if kind == 'devices':
        query = query.filter(Device.id.not_in(tracked_devices()))
    if term:
        if kind == 'devices':
            query = search_devices(query, term)
        else:
            fields = {
                'providers': (Provider.name, Provider.contract_number, Provider.object_location, Provider.address),
                'cubes': (SoftwareCube.name, SoftwareCube.contract_number, SoftwareCube.object_location),
                'guest_wifi': (GuestWifi.ssid, GuestWifi.city, GuestWifi.organization),
                'todo': (Todo.title, Todo.description),
                'password_manager': (PasswordEntry.name, PasswordFolder.name),
                'documents': (Document.title, Document.document_number),
            }[kind]
            query = query.filter(or_(*(field.ilike(f'%{term}%') for field in fields)))
    rows = query.order_by(name, key).offset(offset).limit(per_page + 1).all()
    return rows[:per_page], len(rows) > per_page


def checked_resource_id(site, kind, value, *, unlink=False):
    if kind == 'kkm':
        if not value or len(value) > 128 or (not unlink and value not in _kkm_objects()):
            abort(404)
        return value
    if not value.isascii() or not value.isdigit() or len(value) > 10 or int(value) > 2147483647:
        abort(400)
    row = source_query(site, kind).filter(FIELDS[kind][0] == int(value)).first_or_404()
    return row.id
