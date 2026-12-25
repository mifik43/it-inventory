"""Validate saved endpoints and allowlisted Guacamole 1.6 profile settings.

This module never connects to arbitrary hosts and never accepts raw Guacamole
parameters from a browser. The gateway must have its own managed-network egress
policy; configuration readiness is not a test of network reachability.
"""
import hashlib
import hmac
import json
import re
from ipaddress import ip_address
from urllib.parse import urlsplit

from flask import current_app

from templates.password_manager.ssh_keys import normalize_ssh_key

PORTS = {'ssh': 22, 'rdp': 3389, 'vnc': 5900}
MAX_LAUNCH_URL = 7000

COMMON_OPTIONS = {'clipboard': {'allow', 'no-copy', 'no-paste', 'blocked'}}
ENUM_OPTIONS = {
    'ssh': {'ssh_auth': {'password', 'key'}},
    'rdp': {'rdp_security': {'auto', 'nla', 'nla-ext', 'tls'},
            'rdp_resize': {'fixed', 'display-update', 'reconnect'},
            'rdp_depth': {'8', '16', '24'},
            'rdp_layout': {'en-us-qwerty', 'en-gb-qwerty', 'de-de-qwertz', 'failsafe'},
            'rdp_audio': {'on', 'off'}},
    'vnc': {'vnc_mode': {'control', 'view'},
            'vnc_cursor': {'local', 'remote'}, 'vnc_depth': {'8', '16', '24', '32'},
            'vnc_resize': {'auto', 'fixed'}},
}
NUMBER_OPTIONS = {
    'ssh': {'timeout': (5, 120), 'ssh_keepalive': (0, 120), 'ssh_font': (8, 24)},
    'rdp': {'timeout': (5, 120), 'rdp_width': (640, 3840), 'rdp_height': (480, 2160)},
    'vnc': {},
}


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
    if not isinstance(key, str) or not re.fullmatch(r'[0-9a-fA-F]{32}', key):
        raise ValueError('Администратор должен настроить ключ JSON-аутентификации Guacamole.')
    return url.rstrip('/') + '/', key


def target(address, port, protocol):
    """Accept DNS, IPv4, IPv6, host:port or [IPv6]:port, not URLs."""
    if protocol not in PORTS:
        raise ValueError('Тип подключения должен быть SSH, RDP или VNC.')
    raw = (address or '').strip()
    if not raw or '%' in raw:
        raise ValueError('Укажите IP-адрес или имя узла.')
    inline_port = None
    explicit = port is not None and port != ''
    if raw.startswith('['):
        match = re.fullmatch(r'\[([^\[\]]+)\](?::([0-9]+))?', raw)
        if not match:
            raise ValueError('Проверьте адрес IPv6 и порт.')
        raw, inline_port = match.groups()
        try:
            if ip_address(raw).version != 6:
                raise ValueError()
        except ValueError:
            raise ValueError('В квадратных скобках должен быть IPv6-адрес.') from None
    elif raw.count(':') == 1:
        raw, inline_port = raw.split(':')
    if inline_port is not None and explicit:
        raise ValueError('Укажите порт только один раз.')
    number = str(inline_port if inline_port is not None else (port if explicit else PORTS[protocol]))
    if not re.fullmatch('[0-9]{1,5}', number) or not 1 <= int(number) <= 65535:
        raise ValueError('Порт должен быть числом от 1 до 65535.')
    try:
        host = str(ip_address(raw))
    except ValueError:
        try:
            host = raw.encode('idna').decode('ascii').lower()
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
    if not isinstance(identity, str) or len(identity) > 2048 or '\r' in identity or '\n' in identity:
        raise ValueError('Укажите один проверенный ключ или отпечаток сервера.')
    if protocol == 'rdp':
        fingerprint = re.sub(r'^sha[- ]?256\s*(?:fingerprint\s*[=:]\s*|[:=]\s*)?', '',
                             identity.strip(), flags=re.IGNORECASE)
        fingerprint = fingerprint.replace(':', '').replace(' ', '').lower()
        if not re.fullmatch('[a-f0-9]{64}', fingerprint):
            raise ValueError('Укажите отпечаток SHA-256 сертификата RDP из 64 шестнадцатеричных цифр.')
        return {'cert-fingerprints': 'sha256:' + bytes.fromhex(fingerprint).hex(':')}
    if protocol == 'ssh':
        fields = identity.strip().split(maxsplit=3)
        if len(fields) < 3 or not re.fullmatch(
            r'(?:ssh-rsa|ssh-ed25519|ecdsa-sha2-nistp(?:256|384|521))', fields[1]
        ) or not re.fullmatch(r'[A-Za-z0-9+/]+=*', fields[2]):
            raise ValueError('Укажите одну строку OpenSSH known_hosts.')
        return {'host-key': ' '.join(fields[:3])}
    raise ValueError('Проверку ключа можно задать для SSH и RDP.')


def normalized_options(protocol, values):
    """Validate form data and stored JSON again at launch. No free-form params."""
    if protocol not in PORTS:
        raise ValueError('Недопустимый протокол подключения.')
    if values is None:
        return {}
    if not isinstance(values, dict):
        raise ValueError('Повреждены настройки подключения. Исправьте профиль.')
    enums = {**COMMON_OPTIONS, **ENUM_OPTIONS[protocol]}
    numbers = NUMBER_OPTIONS[protocol]
    options = {}
    for key, value in values.items():
        if key not in enums and key not in numbers:
            raise ValueError('Параметр не поддерживается выбранным протоколом.')
        if value == '':
            continue
        if not isinstance(value, str):
            raise ValueError('Некорректное значение параметра подключения.')
        if key in enums:
            if value not in enums[key]:
                raise ValueError('Недопустимое значение параметра подключения.')
            options[key] = value
        else:
            minimum, maximum = numbers[key]
            if not re.fullmatch(r'[0-9]{1,4}', value) or not minimum <= int(value) <= maximum:
                raise ValueError(f'Числовой параметр должен быть от {minimum} до {maximum}.')
            if key == 'ssh_keepalive' and int(value) == 1:
                raise ValueError('SSH keepalive: 0 (выключено) или не менее 2 секунд.')
            options[key] = str(int(value))
    if ('rdp_width' in options) != ('rdp_height' in options):
        raise ValueError('Для фиксированного экрана RDP укажите обе стороны разрешения.')
    return options


def form_options(protocol, form):
    values = {}
    for key in form:
        if key.startswith('opt_'):
            submitted = form.getlist(key)
            if len(submitted) != 1:
                raise ValueError('Параметр подключения указан несколько раз.')
            # Without JS, empty fields for other protocols are harmless.
            value = submitted[0].strip()
            if value:
                values[key[4:]] = value
    return normalized_options(protocol, values)


def profile_parameters(protocol, options):
    opts = normalized_options(protocol, options)
    params = {}
    clipboard = opts.get('clipboard')
    if clipboard in ('no-copy', 'blocked'):
        params['disable-copy'] = 'true'
    if clipboard in ('no-paste', 'blocked'):
        params['disable-paste'] = 'true'
    mapping = {
        'timeout': 'timeout', 'ssh_keepalive': 'server-alive-interval', 'ssh_font': 'font-size',
        'rdp_resize': 'resize-method', 'rdp_depth': 'color-depth', 'rdp_width': 'width',
        'rdp_height': 'height', 'rdp_layout': 'server-layout',
        'vnc_cursor': 'cursor', 'vnc_depth': 'color-depth',
    }
    for source, dest in mapping.items():
        if source in opts and not (source == 'rdp_resize' and opts[source] == 'fixed'):
            params[dest] = opts[source]
    if opts.get('rdp_security') not in (None, 'auto'):
        params['security'] = opts['rdp_security']
    if opts.get('rdp_audio') == 'off':
        params['disable-audio'] = 'true'
    if opts.get('vnc_resize') == 'fixed':
        params['disable-display-resize'] = 'true'
    if opts.get('vnc_mode') == 'view':
        params['read-only'] = 'true'
        # Read-only should not inject clipboard data on a shared desktop.
        params['disable-paste'] = 'true'
    return params



def literal_parameter(value):
    # Guacamole interpolates its own parameter tokens. Vault values are literal.
    return value.replace('${', '$${')


def credential_parameters(protocol, options, username, secret):
    opts = normalized_options(protocol, options)
    params = {}
    if username:
        if protocol == 'rdp' and '\\' in username:
            domain, username = username.split('\\', 1)
            if not domain or not username or '\\' in username:
                raise ValueError('Проверьте формат логина RDP: ДОМЕН\\пользователь или user@domain.')
            params['domain'] = literal_parameter(domain)
        params['username'] = literal_parameter(username)
    if protocol == 'ssh' and opts.get('ssh_auth') == 'key':
        if not username:
            raise ValueError('Для SSH-ключа укажите логин в записи хранилища.')
        params['private-key'] = normalize_ssh_key(secret)
    elif secret:
        if secret.lstrip().startswith('-----BEGIN OPENSSH PRIVATE KEY-----'):
            raise ValueError('В записи сохранён SSH-ключ. Выберите SSH и вход по ключу.')
        params['password'] = literal_parameter(secret)
    return params


def profile_version(item, device):
    """Opaque optimistic revision, also changes if device IP fallback changes."""
    data = json.dumps([device.id, item.id, item.kind, item.name, item.address, item.port,
                       item.server_identity, item.entry_id, item.remote_options, device.ip_address],
                      ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()
    secret = current_app.secret_key
    if isinstance(secret, str):
        secret = secret.encode()
    return hmac.new(secret, b'equipment-profile:' + data, hashlib.sha256).hexdigest()


def connection_parameters(item, device):
    protocol = item.kind.strip().lower()
    if protocol not in PORTS:
        raise ValueError('Тип подключения должен быть SSH, RDP или VNC.')
    host, port = target(item.address or device.ip_address, item.port, protocol)
    return protocol, {'hostname': host, 'port': str(port), **identity_options(protocol, item.server_identity),
                      **profile_parameters(protocol, item.remote_options)}


def connection_summary(item, device):
    """No passwords or private keys are ever read during configuration display."""
    protocol, params = connection_parameters(item, device)
    identity = ('pinned' if item.server_identity else
                'unverified' if protocol == 'ssh' else 'certificate' if protocol == 'rdp' else 'vnc')
    options = normalized_options(protocol, item.remote_options)
    return dict(id=item.id, name=item.name, protocol=protocol.upper(),
                hostname=params['hostname'], port=params['port'], version=profile_version(item, device),
                identity=identity, auth='key' if options.get('ssh_auth') == 'key' else 'password',
                view_only=options.get('vnc_mode') == 'view', clipboard=options.get('clipboard', 'allow'),
                inherited=not item.address)
