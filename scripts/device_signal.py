#!/usr/bin/env python3
"""Send one availability signal, optionally with a local computer inventory."""
import argparse
from http.client import HTTPSConnection, HTTPException
from ipaddress import ip_address
import json
from pathlib import Path
import platform
import re
import socket
from urllib.parse import urlsplit


def _label(value):
    return ''.join(c for c in value if c.isprintable()).strip()[:200] or '—'


def _cpu_model():
    try:
        if platform.system() == 'Linux':
            with open('/proc/cpuinfo', encoding='utf-8', errors='replace') as source:
                for line in source:
                    key, _, value = line.partition(':')
                    if key.strip() == 'model name':
                        return value.strip()
        if platform.system() == 'Windows':
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r'HARDWARE\DESCRIPTION\System\CentralProcessor\0') as key:
                return winreg.QueryValueEx(key, 'ProcessorNameString')[0]
    except OSError:
        pass
    return platform.processor() or platform.machine()


def _disks(psutil):
    disks = {}
    windows = platform.system() == 'Windows'
    for part in psutil.disk_partitions():
        if windows:
            if 'fixed' not in part.opts.lower().split(','):
                continue
            name = part.device
        elif part.mountpoint == '/':
            name = '/'
        elif part.device.startswith('/dev/') and part.fstype not in ('squashfs', 'iso9660'):
            name = part.device
        else:
            continue
        try:
            usage = psutil.disk_usage(part.mountpoint)
        except OSError:
            continue
        if usage.total:
            name = _label(name)
            disks[name] = dict(name=name, fs=_label(part.fstype), total=usage.total, free=usage.free)
    if not windows and '/' not in disks:
        # Some systems (including containers) omit the root volume from disk_partitions().
        usage = psutil.disk_usage('/')
        if usage.total:
            disks['/'] = dict(name='/', fs='—', total=usage.total, free=usage.free)
    return [disks[name] for name in sorted(disks)[:32]]


def _network(psutil):
    interfaces = []
    try:
        adapters = psutil.net_if_addrs()
    except OSError:
        return []
    for name, addresses in sorted(adapters.items()):
        ips = set()
        mac = None
        for address in addresses:
            if address.family == psutil.AF_LINK:
                value = address.address.upper().replace('-', ':')
                if re.fullmatch(r'(?:[0-9A-F]{2}:){5}[0-9A-F]{2}', value) and value != '00:00:00:00:00:00':
                    mac = value
            elif address.family in (socket.AF_INET, socket.AF_INET6):
                ip = ip_address(address.address.split('%')[0])
                if not (ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified):
                    ips.add(str(ip))
        if ips or mac:
            interfaces.append(dict(name=_label(name), mac=mac, ips=sorted(ips)[:16]))
    return interfaces[:32]


def collect_inventory():
    try:
        import psutil
    except ImportError:
        raise ValueError('Для сбора характеристик установите psutil через python -m pip install psutil.') from None
    os_name = f'{platform.system()} {platform.release()}'
    if platform.system() == 'Linux' and hasattr(platform, 'freedesktop_os_release'):
        try:
            os_name = platform.freedesktop_os_release().get('PRETTY_NAME') or os_name
        except OSError:
            pass
    return dict(hostname=_label(platform.node()), os=_label(os_name), arch=_label(platform.machine()),
                cpu=_label(_cpu_model()), cores=psutil.cpu_count(logical=False), threads=psutil.cpu_count(),
                ram=psutil.virtual_memory().total, disks=_disks(psutil), network=_network(psutil))


def send_signal(origin, token_file, state, *, inventory=False):
    url = urlsplit(origin)
    if (url.scheme != 'https' or not url.hostname or url.username is not None or url.port == 0
            or url.path not in ('', '/') or url.query or url.fragment):
        raise ValueError('Укажите HTTPS-адрес сайта без пути и параметров.')
    token = token_file.read_text(encoding='utf-8-sig').strip()
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        raise ValueError('Проверьте файл токена.')
    payload = {'state': state}
    if inventory:
        if state != 'up':
            raise ValueError('Для сбора характеристик используйте состояние up.')
        payload['inventory'] = collect_inventory()
    connection = HTTPSConnection(url.hostname, url.port, timeout=10)
    try:
        connection.request('POST', '/monitoring/devices/signal', body=json.dumps(payload),
                           headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
        status = connection.getresponse().status
        if status != 204:
            raise HTTPException(f'Сервер вернул HTTP {status}.')
    finally:
        connection.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description='Отправить один сигнал доступности устройства.')
    parser.add_argument('origin', help='HTTPS-адрес IT Inventory')
    parser.add_argument('token_file', type=Path, help='Файл с токеном устройства')
    parser.add_argument('state', choices=['up', 'down'], nargs='?', default='up')
    parser.add_argument('--inventory', action='store_true', help='Передать характеристики компьютера вместе с up')
    args = parser.parse_args()
    try:
        send_signal(args.origin, args.token_file, args.state, inventory=args.inventory)
    except (OSError, ValueError, HTTPException) as exc:
        parser.exit(1, f'Сигнал не отправлен. {exc}\n')
