"""Validate reports before changing the device's availability or stored profile."""
from datetime import datetime, timedelta
from ipaddress import ip_address
import re

from sqlalchemy import and_

from models import Device, DeviceProfile, db

PROFILE_JOIN = and_(DeviceProfile.device_id == Device.id, DeviceProfile.organization_id == Device.organization_id)
MAX_AGE = timedelta(hours=48)
PROFILE_FILTERS = {'': 'Все устройства', 'present': 'Есть отчёт агента', 'low': 'Мало места на диске',
                   'stale': 'Отчёт старше 48 часов', 'missing': 'Нет отчёта агента'}


def _require(condition):
    if not condition:
        raise ValueError('Некорректный отчёт агента.')


def _text(value):
    _require(isinstance(value, str) and 0 < len(value) <= 200 and value.isprintable() and value.strip())
    return value.strip()


def _number(value, minimum=1, maximum=2**63 - 1):
    _require(type(value) is int and minimum <= value <= maximum)
    return value


def _items(value, limit):
    _require(isinstance(value, list) and len(value) <= limit)
    return value


def validate_report(data):
    fields = {'hostname', 'os', 'arch', 'cpu', 'cores', 'threads', 'ram', 'disks', 'network'}
    _require(isinstance(data, dict) and data.keys() == fields)
    result = {key: _text(data[key]) for key in ('hostname', 'os', 'arch', 'cpu')}
    result['ram'] = _number(data['ram'])
    for key in ('cores', 'threads'):
        result[key] = None if data[key] is None else _number(data[key], maximum=65536)

    disks = {}
    for disk in _items(data['disks'], 32):
        _require(isinstance(disk, dict) and disk.keys() == {'name', 'fs', 'total', 'free'})
        name = _text(disk['name'])
        _require(name not in disks)
        total = _number(disk['total'])
        disks[name] = dict(name=name, fs=_text(disk['fs']), total=total, free=_number(disk['free'], 0, total))
    result['disks'] = [disks[name] for name in sorted(disks)]

    network = {}
    for adapter in _items(data['network'], 32):
        _require(isinstance(adapter, dict) and adapter.keys() == {'name', 'mac', 'ips'})
        name = _text(adapter['name'])
        _require(name not in network)
        mac = adapter['mac']
        if mac is not None:
            mac = _text(mac).replace('-', ':').upper()
            _require(re.fullmatch(r'(?:[0-9A-F]{2}:){5}[0-9A-F]{2}', mac))
        ips = set()
        for value in _items(adapter['ips'], 16):
            raw = _text(value)
            _require('%' not in raw)
            address = ip_address(raw)
            _require(not (address.is_loopback or address.is_multicast or address.is_unspecified))
            ips.add(str(address))
        network[name] = dict(name=name, mac=mac, ips=sorted(ips))
    result['network'] = [network[name] for name in sorted(network)]
    return result


def capacity(size):
    for unit, scale in (('ТиБ', 40), ('ГиБ', 30), ('МиБ', 20), ('КиБ', 10)):
        if size >= 1 << scale:
            return f'{size / (1 << scale):.2f} {unit}'
    return f'{size} Б'


def configuration(data):
    # Disk usage and DHCP addresses change frequently. Keep them out of the change log.
    return {
        'Имя компьютера': data['hostname'], 'ОС': data['os'], 'Архитектура': data['arch'],
        'Процессор': data['cpu'], 'Ядра': data['cores'], 'Потоки': data['threads'],
        'Память': capacity(data['ram']),
        'Разделы': ', '.join(f"{d['name']} {d['fs']} {capacity(d['total'])}" for d in data['disks']),
        'Сетевые адаптеры': ', '.join(f"{a['name']} {a['mac'] or ''}".strip() for a in data['network']),
    }


def save_profile(device, data, now):
    """The signal handler already holds the device and monitor locks."""
    profile = db.session.get(DeviceProfile, (device.id, device.organization_id))
    if profile is None:
        profile = DeviceProfile(device_id=device.id, organization_id=device.organization_id)
        db.session.add(profile)
    else:
        old = configuration(profile.data)
        diff = [[key, old[key], value] for key, value in configuration(data).items() if old[key] != value]
        if diff:
            profile.changes = [dict(at=now.isoformat(), fields=diff), *profile.changes[:9]]
    profile.data = data
    profile.received_at = now
    profile.low_space = any(disk['free'] * 10 < disk['total'] for disk in data['disks'])


def profile_context(device, now):
    profile = db.session.get(DeviceProfile, (device.id, device.organization_id))
    if not profile:
        return {}
    return dict(profile=profile, stale=profile.received_at < now - MAX_AGE, capacity=capacity,
                changes=[(datetime.fromisoformat(item['at']), item['fields']) for item in profile.changes])
