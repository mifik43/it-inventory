#!/usr/bin/env python3
"""Send one availability signal, optionally with a local computer inventory."""
import argparse
import getpass
import json
import os
import platform
import re
import socket
import time
import warnings
from http.client import HTTPException, HTTPSConnection
from ipaddress import ip_address, ip_network
from pathlib import Path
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


def tcp_state(host, port, network):
    """Check one numeric address on an explicitly configured office network.

    No DNS, scans, login, protocol data or server-controlled target lists.
    """
    try:
        addr = ip_address(host)
        subnet = ip_network(network, strict=True)
        if (addr.version != subnet.version or addr not in subnet or subnet.prefixlen == 0
                or addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified
                or addr.is_reserved or getattr(addr, 'ipv4_mapped', None) is not None
                or getattr(addr, 'scope_id', None) is not None
                or addr in (ip_address('fd00:ec2::254'), ip_address('100.100.100.200'))
                or (addr.version == 4 and subnet.prefixlen < 31
                    and addr in (subnet.network_address, subnet.broadcast_address))
                or not 1 <= port <= 65535):
            raise ValueError
    except (ValueError, TypeError):
        raise ValueError('Укажите один допустимый IP, TCP-порт и точную разрешённую подсеть.') from None
    family = socket.AF_INET if addr.version == 4 else socket.AF_INET6
    endpoint = (str(addr), port) if addr.version == 4 else (str(addr), port, 0, 0)
    try:
        with socket.socket(family, socket.SOCK_STREAM) as conn:
            conn.settimeout(2.0)
            conn.connect(endpoint)
        return 'up'
    except OSError:
        return 'down'


def confirmed_tcp_state(host, port, network):
    """Report a TCP failure only after two independent local attempts."""
    if tcp_state(host, port, network) == 'up':
        return 'up'
    time.sleep(5)
    return tcp_state(host, port, network)


def save_token_file(token_file):
    """Prompt without echo and create a private file, never overwrite a path."""
    if os.path.lexists(token_file):
        raise ValueError('Файл токена уже существует. Выберите новое имя; существующий файл не изменён.')
    try:
        # getpass can fall back to echoing input without a real console.
        # Treat that warning as an error before any secret is read.
        with warnings.catch_warnings():
            warnings.simplefilter('error', getpass.GetPassWarning)
            token = getpass.getpass('Вставьте токен устройства (ввод скрыт), затем Enter: ').strip()
    except (getpass.GetPassWarning, EOFError, KeyboardInterrupt):
        raise ValueError('Нужен интерактивный терминал со скрытым вводом. Файл не создан.') from None
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        raise ValueError('Токен должен состоять из 43 символов. Файл не создан.')
    try:
        # Exclusive create also rejects symlinks, including dangling links.
        fd = os.open(token_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        raise ValueError('Файл токена уже существует. Выберите новое имя; существующий файл не изменён.') from None
    except OSError:
        raise ValueError('Не удалось создать файл токена. Проверьте папку и права записи.') from None
    try:
        with os.fdopen(fd, 'w', encoding='ascii') as target:
            # POSIX only; on Windows the file inherits the directory ACL.
            if hasattr(os, 'fchmod'):
                os.fchmod(target.fileno(), 0o600)
            target.write(token + '\n')
    except OSError:
        raise ValueError('Не удалось записать файл токена полностью. Проверьте диск и выберите новое имя файла.') from None


def signal_credentials(origin, token_file):
    """Validate local setup before a TCP attempt, inventory read or HTTPS POST."""
    try:
        url = urlsplit(origin)
        port = url.port
        if (url.scheme != 'https' or not url.hostname or url.username is not None
                or url.password is not None or port == 0
                or url.path not in ('', '/') or url.query or url.fragment):
            raise ValueError
    except (TypeError, ValueError):
        raise ValueError('Укажите доверенный HTTPS-адрес сайта без пути и параметров; замените адрес из примера.') from None
    try:
        token = token_file.read_text(encoding='utf-8-sig').strip()
    except FileNotFoundError:
        raise ValueError('Файл токена не найден. Сначала выполните python3 device_signal.py --save-token device.token (где device.token — нужный путь), '
                         'или укажите путь к существующему файлу. Не передавайте сам токен в командной строке.') from None
    except (OSError, UnicodeError):
        raise ValueError('Не удалось прочитать файл токена. Проверьте путь, права чтения и формат UTF-8.') from None
    if not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        raise ValueError('Проверьте файл токена: в нём должен быть только токен этого устройства.')
    return url, token


def send_signal(origin, token_file, state, *, inventory=False):
    url, token = signal_credentials(origin, token_file)
    send_prepared_signal(url, token, state, inventory=inventory)


def send_prepared_signal(url, token, state, *, inventory=False):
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


def main(argv=None):
    parser = argparse.ArgumentParser(description='Отправить один сигнал доступности устройства или создать файл токена.')
    parser.add_argument('--save-token', type=Path, metavar='FILE', help='Создать новый файл токена со скрытым вводом; не отправляет сигнал')
    parser.add_argument('origin', nargs='?', help='HTTPS-адрес IT Inventory')
    parser.add_argument('token_file', type=Path, nargs='?', help='Файл с токеном устройства')
    parser.add_argument('state', choices=['up', 'down'], nargs='?', default='up')
    parser.add_argument('--inventory', action='store_true', help='Передать характеристики компьютера вместе с up')
    parser.add_argument('--tcp-host', help='Один числовой IP контролируемого устройства')
    parser.add_argument('--tcp-port', type=int, help='TCP-порт сервиса')
    parser.add_argument('--network', help='Разрешённая подсеть CIDR, например 192.0.2.0/24')
    args = parser.parse_args(argv)
    try:
        probe = (args.tcp_host, args.tcp_port, args.network)
        if args.save_token is not None:
            if args.origin is not None or args.token_file is not None or args.inventory or any(value is not None for value in probe):
                parser.error('--save-token используется отдельно, без адреса, состояния и параметров проверки.')
            save_token_file(args.save_token)
            print('Файл токена создан. Используйте его путь в команде агента. Сигнал не отправлялся.')
            return
        if args.origin is None or args.token_file is None:
            parser.error('Укажите HTTPS-адрес и путь к файлу токена или используйте --save-token FILE.')
        if any(value is not None for value in probe) and (
                any(value is None for value in probe) or args.inventory or args.state != 'up'):
            raise ValueError('TCP: задайте все три параметра, без --inventory и состояния down.')
        url, token = signal_credentials(args.origin, args.token_file)
        if any(value is not None for value in probe):
            state = confirmed_tcp_state(*probe)
        else:
            state = args.state
        send_prepared_signal(url, token, state, inventory=args.inventory)
    except (OSError, ValueError, HTTPException) as exc:
        message = 'Файл токена не удалось сохранить' if args.save_token is not None else 'Сигнал не отправлен'
        parser.exit(1, f'{message}. {exc}\n')


if __name__ == '__main__':
    main()
