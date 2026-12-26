"""Saved topology and explicitly linked inventory status. Never performs a network probe."""
import json
from datetime import timedelta

from flask import abort, url_for
from sqlalchemy import or_
from sqlalchemy.orm import joinedload, load_only

from models import (
    Device,
    DeviceMonitor,
    NetworkDevice,
    NetworkGraph,
    NetworkGraphDevice,
    NetworkScan,
)
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user_permissions
from templates.network_scan.scope import vault_choices
from templates.roles.permissions import Permissions as P

ROLE_LABELS = {
    'router': 'Роутер', 'switch': 'Коммутатор', 'server': 'Сервер', 'cloud': 'Облако',
    'computer': 'Компьютер', 'printer': 'Принтер', 'firewall': 'Firewall', 'other': 'Другое',
}
STATUS_LABELS = {
    'up': 'На связи', 'down': 'Нет связи', 'waiting': 'Ожидаем сигнал',
    'unmonitored': 'Без мониторинга', 'unlinked': 'Нет привязки', 'restricted': 'Статус недоступен',
}


def can_manage():
    rights = get_current_user_permissions()
    return P.network_graph_manage in rights or P.network_scan_manage in rights


def can_import():
    rights = get_current_user_permissions()
    return can_manage() and (P.network_scan_read in rights or P.network_scan_manage in rights)


def inventory_access():
    return P.devices_read in get_current_user_permissions() and is_module_enabled('devices')


def monitoring_access():
    return (inventory_access() and P.monitoring_read in get_current_user_permissions()
            and is_module_enabled('monitoring'))


def credential_access():
    return P.password_manager_read in get_current_user_permissions() and is_module_enabled('password_manager')


def graph_organizations():
    return selected_organization_scope()[0]


def graphs():
    return NetworkGraph.query.filter(NetworkGraph.organization_id.in_([org.id for org in graph_organizations()]))


def graph_by_id(graph_id, *, lock=False):
    query = graphs().filter_by(id=graph_id)
    return (query.with_for_update() if lock else query).first_or_404()


def graph_entries(graph):
    return graph.devices.join(NetworkDevice).join(NetworkScan).filter(NetworkScan.organization_id == graph.organization_id)


def map_entries(graph):
    # Historical duplicate imports are possible. Render each scanned device once;
    # only relationships among the retained nodes are eligible to be drawn.
    unique = {}
    for entry in graph_entries(graph).order_by(NetworkGraphDevice.id).options(
        load_only(NetworkGraphDevice.id, NetworkGraphDevice.device_id, NetworkGraphDevice.device_role,
                  NetworkGraphDevice.parent_device_id, NetworkGraphDevice.parent_confirmed,
                  NetworkGraphDevice.inventory_device_id, NetworkGraphDevice.password_entry_id, NetworkGraphDevice.comment),
        joinedload(NetworkGraphDevice.device),
    ):
        unique.setdefault(entry.device_id, entry)
    return list(unique.values())


def _time(value):
    return (value + timedelta(hours=3)).strftime('%d.%m.%Y %H:%M') if value else None


def _ports(raw):
    try:
        values = json.loads(raw) if raw else []
    except (TypeError, ValueError):
        return []
    if not isinstance(values, list):
        return []
    # Scan records are historical; never make a probe or interpret port text as commands.
    return [str(v)[:100] for v in values[:100] if isinstance(v, (str, int))]


def inventory_choices(graph, term):
    if not can_manage() or not inventory_access():
        abort(403)
    query = Device.query.filter_by(organization_id=graph.organization_id)
    if term:
        query = query.filter(or_(*[column.icontains(term, autoescape=True) for column in (
            Device.name, Device.ip_address, Device.mac_address, Device.serial_number,
        )]))
    rows = query.with_entities(Device.id, Device.name, Device.ip_address, Device.mac_address,
                               Device.serial_number).order_by(Device.name, Device.id).limit(51).all()
    return {'items': [{'id': row.id, 'name': row.name, 'ip_address': row.ip_address,
                       'mac_address': row.mac_address, 'serial_number': row.serial_number} for row in rows[:50]],
            'more': len(rows) > 50}


def snapshot(graph, entries=None):
    entries = map_entries(graph) if entries is None else entries
    by_entry = {entry.id: entry for entry in entries}
    choices = vault_choices(graph.organization_id) if credential_access() else {}
    inventory = {}
    statuses = {}
    can_inventory = inventory_access()
    can_monitor = monitoring_access()
    if can_inventory:
        ids = {e.inventory_device_id for e in entries if e.inventory_device_id}
        if ids:
            inventory = {row.id: row for row in Device.query.filter(
                Device.id.in_(ids), Device.organization_id == graph.organization_id,
            ).with_entities(Device.id, Device.name, Device.ip_address, Device.mac_address)}
            if can_monitor:
                statuses = {row.device_id: row for row in DeviceMonitor.query.filter(
                    DeviceMonitor.device_id.in_(inventory), DeviceMonitor.organization_id == graph.organization_id,
                ).with_entities(DeviceMonitor.device_id, DeviceMonitor.state, DeviceMonitor.last_signal)}
    nodes, edges = [], []
    for entry in entries:
        device = entry.device
        role = entry.device_role if entry.device_role in ROLE_LABELS else 'other'
        asset = inventory.get(entry.inventory_device_id)
        monitor = statuses.get(asset.id) if asset else None
        state = ('restricted' if not can_monitor else 'unlinked' if asset is None else
                 monitor.state if monitor and monitor.state in ('up', 'down', 'waiting') else 'unmonitored')
        parent = by_entry.get(entry.parent_device_id)
        if parent is entry:
            parent = None
        confirmed = bool(parent and entry.parent_confirmed)
        access = entry.password_entry_id in choices
        node = {
            'id': device.id,
            'label': device.hostname or device.ip_address,
            'ip_address': device.ip_address,
            'hostname': device.hostname,
            'vendor': device.vendor,
            'os_info': device.os_info,
            'mac_address': device.mac_address,
            'response_time': device.response_time,
            'last_seen': _time(device.last_seen),
            'ports': _ports(device.ports),
            'comment': entry.comment or '',
            'role': role,
            'device_role': role,
            'role_label': ROLE_LABELS[role],
            'parent_device_id': parent.device_id if parent else None,
            'parent_confirmed': confirmed,
            'status': state,
            'status_label': STATUS_LABELS[state],
            'last_signal': _time(monitor.last_signal) if monitor else None,
            'inventory': ({'id': asset.id, 'name': asset.name, 'ip_address': asset.ip_address,
                           'mac_address': asset.mac_address, 'url': url_for('devices.card', device_id=asset.id)}
                          if asset else None),
            # Never include login, ciphertext or a vault record outside the user's ACL.
            'login': '',
            'has_password': access,
            'password_entry_id': entry.password_entry_id if access else None,
            'password_entry_name': choices.get(entry.password_entry_id) if access else None,
            'password_entry_url': url_for('password_manager.view_entry', entry_id=entry.password_entry_id) if access else None,
        }
        nodes.append(node)
        if parent:
            edges.append({'from': parent.device_id, 'to': device.id, 'confirmed': confirmed,
                          'title': 'Подтверждённая связь' if confirmed else 'Старая неподтверждённая связь'})
    return {'nodes': nodes, 'edges': edges, 'monitoring_access': can_monitor,
            'inventory_access': can_inventory}


def parse_id(value):
    if value is None or value == '':
        return None
    if type(value) is int and 0 < value <= 2147483647:
        return value
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 10:
        number = int(value)
        if 0 < number <= 2147483647:
            return number
    abort(400, description='Некорректный идентификатор')


def change_entry(graph, entry, data):
    """Validate all requested changes before writing any; the caller locks the graph."""
    keys = {'device_role', 'parent_device_id', 'parent_confirmed', 'comment', 'inventory_device_id', 'password_entry_id'}
    if not isinstance(data, dict) or not data or data.keys() - keys:
        abort(400)
    updates = {}
    if 'device_role' in data:
        role = data['device_role']
        if not isinstance(role, str) or role not in ROLE_LABELS:
            abort(400, description='Неизвестная роль устройства')
        updates['device_role'] = role
    if 'comment' in data:
        comment = data['comment']
        if not isinstance(comment, str) or len(comment) > 5000 or '\x00' in comment:
            abort(400, description='Комментарий должен содержать не более 5000 символов')
        updates['comment'] = comment.strip()
    if 'parent_device_id' in data or 'parent_confirmed' in data:
        if 'parent_device_id' not in data:
            abort(400)
        parent_id = parse_id(data['parent_device_id'])
        confirmed = data.get('parent_confirmed', False)
        if type(confirmed) is not bool:
            abort(400)
        rows = graph_entries(graph).all()
        by_device = {row.device_id: row for row in reversed(rows)}
        by_id = {row.id: row for row in rows}
        parent = by_device.get(parent_id) if parent_id else None
        if parent_id is not None and not parent:
            abort(400, description='Родитель не найден в этой карте')
        seen = {entry.id}
        current = parent
        while current:
            if current.id in seen:
                abort(400, description='Цикл иерархии')
            seen.add(current.id)
            if current.parent_device_id and current.parent_device_id not in by_id:
                abort(400, description='Родительская цепочка содержит недоступный узел')
            current = by_id.get(current.parent_device_id)
        if parent and parent.id != entry.parent_device_id and not confirmed:
            abort(400, description='Подтвердите выбранную связь')
        updates['parent_device_id'] = parent.id if parent else None
        updates['parent_confirmed'] = bool(parent and confirmed)
    if 'inventory_device_id' in data:
        if not inventory_access():
            abort(403)
        value = parse_id(data['inventory_device_id'])
        if value is not None and not Device.query.filter_by(id=value, organization_id=graph.organization_id).first():
            abort(404)
        updates['inventory_device_id'] = value
    if 'password_entry_id' in data:
        if not credential_access():
            abort(403)
        value = data['password_entry_id']
        choices = vault_choices(graph.organization_id)
        if value is not None and (type(value) is not int or value not in choices):
            abort(404)
        # Don't allow a user to remove a credential they cannot see.
        if entry.password_entry_id and entry.password_entry_id not in choices:
            abort(403)
        updates.update(password_entry_id=value, password_encrypted=None, login='')
    for key, value in updates.items():
        setattr(entry, key, value)
