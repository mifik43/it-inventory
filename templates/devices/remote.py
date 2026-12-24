"""Validate saved endpoints before handing one connection to Guacamole."""
from ipaddress import ip_address
import re
from urllib.parse import urlsplit

from flask import current_app

PORTS = {'ssh': 22, 'rdp': 3389, 'vnc': 5900}


def gateway_settings():
    url = (current_app.config.get('GUACAMOLE_PUBLIC_URL') or '').strip()
    key = current_app.config.get('GUACAMOLE_JSON_SECRET_KEY') or ''
    try:
        parts = urlsplit(url)
        valid = (parts.scheme == 'https' and parts.hostname and not parts.username
                 and parts.password is None and not parts.query and not parts.fragment
                 and parts.port != 0 and not re.search(r'[\s\\@]', url))
    except ValueError:
        valid = False
    if not valid:
        raise ValueError('Администратор должен настроить HTTPS-адрес Guacamole.')
    if not re.fullmatch(r'[0-9a-fA-F]{32}', key):
        raise ValueError('Администратор должен настроить ключ JSON-аутентификации Guacamole.')
    return url.rstrip('/') + '/', key


def target(address, port, protocol):
    """Also accept host:port and [IPv6]:port from existing equipment records."""
    raw = (address or '').strip()
    if not raw or '%' in raw:
        raise ValueError('Укажите IP-адрес или имя узла.')
    inline_port = None
    if raw.startswith('['):
        match = re.fullmatch(r'\[([a-fA-F0-9:]+)\](?::([0-9]+))?', raw)
        if not match:
            raise ValueError('Проверьте адрес IPv6 и порт.')
        raw, inline_port = match.groups()
    elif raw.count(':') == 1:
        raw, inline_port = raw.split(':')
    if inline_port is not None and port:
        raise ValueError('Укажите порт только один раз.')
    number = str(inline_port if inline_port is not None else (port or PORTS[protocol]))
    if not re.fullmatch('[0-9]{1,5}', number) or not 1 <= int(number) <= 65535:
        raise ValueError('Порт должен быть числом от 1 до 65535.')
    try:
        host = str(ip_address(raw))
    except ValueError:
        try:
            host = raw.encode('idna').decode('ascii')
        except UnicodeError:
            raise ValueError('Проверьте имя узла.') from None
        if (len(host) > 253 or re.fullmatch(r'[0-9.]+', host)
                or not all(re.fullmatch(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?', label)
                           for label in host.rstrip('.').split('.'))):
            raise ValueError('Укажите IP или имя узла без протокола, пути и учётных данных.')
    return host, int(number)


def identity_options(protocol, identity):
    if not identity:
        return {}
    if protocol == 'rdp':
        fingerprint = identity.replace(':', '').replace(' ', '').lower()
        if not re.fullmatch('[a-f0-9]{64}', fingerprint):
            raise ValueError('Укажите отпечаток SHA-256 сертификата RDP из 64 шестнадцатеричных цифр.')
        return {'cert-fingerprints': 'sha256:' + bytes.fromhex(fingerprint).hex(':')}
    if protocol == 'ssh':
        if len(identity) > 2048 or not re.fullmatch(
            r'\S+ +(?:ssh-rsa|ssh-ed25519|ecdsa-sha2-nistp(?:256|384|521)) +[A-Za-z0-9+/]+=*', identity
        ):
            raise ValueError('Укажите одну строку known_hosts без комментария.')
        return {'host-key': identity}
    raise ValueError('Проверку ключа можно задать для SSH и RDP.')


def connection_parameters(item, device):
    protocol = item.kind.strip().lower()
    if protocol not in PORTS:
        raise ValueError('Тип подключения должен быть SSH, RDP или VNC.')
    host, port = target(item.address or device.ip_address, item.port, protocol)
    return protocol, {'hostname': host, 'port': str(port), **identity_options(protocol, item.server_identity)}


def connection_summary(item, device):
    """Only expose the fields needed to identify a connection in the UI."""
    protocol, params = connection_parameters(item, device)
    return dict(id=item.id, name=item.name, protocol=protocol.upper(),
                hostname=params['hostname'], port=params['port'])
