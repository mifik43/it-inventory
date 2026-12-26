"""Global explicit KKM egress allowlist. No DNS, proxies or redirects."""
import ipaddress
import re
import time

import httpx
from sqlalchemy import select

from models import KKMAllowedDestination, KKMSecurityEvent, ModuleSettings, db

PRIVATE = tuple(ipaddress.ip_network(cidr) for cidr in ('10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16'))
MAX_BODY = 2 * 1024 * 1024
READ_PATHS = ('/Execute', '/Logs/', '/OperationsHistory/')
OPERATE_PATHS = ('/RestartKkmservr', '/StopUnits', '/StartUnits')
READ_COMMANDS = ('GetServerData', 'List', 'GetDataKKT')

CLIENT = httpx.Client(
    timeout=httpx.Timeout(connect=3.5, read=5.0, write=3.5, pool=5.0),
    limits=httpx.Limits(max_keepalive_connections=20, max_connections=30),
    trust_env=False, follow_redirects=False, verify=True,
)


class DestinationDenied(ValueError):
    """Safe, user-visible description, without credentials or network exception."""


class TransportError(RuntimeError):
    """Response cannot confirm the operation; the request may already be sent."""


def parse_network(raw):
    if not isinstance(raw, str) or len(raw) > 32:
        raise DestinationDenied('Укажите IPv4 или каноническую подсеть.')
    try:
        network = ipaddress.IPv4Network(raw, strict=True)
    except ValueError:
        raise DestinationDenied('Укажите IPv4 или каноническую подсеть.') from None
    private = any(network.subnet_of(item) for item in PRIVATE)
    # Private networks are bounded, public destinations must be exact.
    # A legacy public HTTP exception requires separate explicit approval in the UI.
    if private and network.prefixlen >= 16:
        return network, True
    if network.prefixlen == 32 and _public_address(network.network_address):
        return network, False
    raise DestinationDenied('Разрешены частные сети /16–/32 либо один публичный IPv4. Специальные адреса запрещены.')


def _public_address(address):
    return (address.is_global and address not in ipaddress.IPv4Network('192.0.0.0/24')
            and not address.is_multicast and not address.is_reserved
            and not address.is_loopback and not address.is_link_local
            and not address.is_unspecified)


def target(obj):
    try:
        if not isinstance(obj.get('host'), str):
            raise ValueError()
        address = ipaddress.IPv4Address(obj.get('host'))
        port = obj.get('port')
        if type(port) is not int or not 1 <= port <= 65535:
            raise ValueError()
    except (ValueError, TypeError):
        raise DestinationDenied('Укажите точный IPv4 и порт; DNS-имена не используются.') from None
    private = any(address in network for network in PRIVATE)
    if not private and not _public_address(address):
        raise DestinationDenied('Специальные адреса и loopback запрещены.')
    scheme = obj.get('scheme', 'http')
    if scheme not in ('http', 'https'):
        raise DestinationDenied('Неизвестный транспорт ККМ.')
    return address, port, scheme


def available_rules():
    # A short independent connection sees revocations even when the caller
    # already has an ORM transaction for the authenticated request.
    with db.engine.connect() as conn:
        return conn.execute(select(KKMAllowedDestination.__table__).order_by(
            KKMAllowedDestination.network, KKMAllowedDestination.port)).all()


def connection_url(obj, *, auto=False, rules=None):
    address, port, scheme = target(obj)
    if auto and scheme == 'http' and not any(address in network for network in PRIVATE):
        raise DestinationDenied('Авторемонт публичного HTTP запрещён.')
    for rule in available_rules() if rules is None else rules:
        network, _ = parse_network(rule.network)
        if port == rule.port and address in network:
            if scheme == 'http' and not rule.legacy_http:
                continue
            if auto and not rule.auto_repair:
                continue
            return f'{scheme}://{address}:{port}'
    raise DestinationDenied('Адрес, порт или режим ККМ не разрешён администратором.')


def readiness(obj, *, rules=None):
    try:
        connection_url(obj, rules=rules)
    except DestinationDenied as exc:
        return str(exc)
    return None


def journal(action, result, *, actor_id=None, object_id=None, destination=None, connection=None):
    values = dict(actor_id=actor_id, object_id=object_id, action=action, result=result, destination=destination)
    if connection is not None:
        connection.execute(KKMSecurityEvent.__table__.insert().values(**values))
    else:
        with db.engine.begin() as conn:
            conn.execute(KKMSecurityEvent.__table__.insert().values(**values))


def equipment_request(obj, method, path, *, auto=False, operate=False, json=None, timeout=None):
    """Only these protocol calls leave Inventory; authorize before constructing auth.

    The literal parsed IP is the connection URL (not the user-supplied string).
    HTTPS uses the standard trusted CA and IP subjectAltName validation.
    """
    if operate:
        if method != 'POST' or path not in OPERATE_PATHS:
            raise DestinationDenied('Неразрешённая команда ККМ.')
    elif path == '/Execute':
        if method != 'POST' or not isinstance(json, dict) or json.get('Command') not in READ_COMMANDS:
            raise DestinationDenied('Неразрешённая команда ККМ.')
    elif method != 'GET' or not (path in READ_PATHS[1:] or re.fullmatch(r'/UnitSettings/[0-9]{1,6}', path)):
        raise DestinationDenied('Неразрешённый путь ККМ.')
    with db.engine.connect() as conn:
        enabled = conn.execute(select(ModuleSettings.is_enabled).where(ModuleSettings.module_key == 'kkm')).scalar()
    if enabled is False:
        raise DestinationDenied('Модуль ККМ отключён.')
    base = connection_url(obj, auto=auto)
    user = obj.get('user', 'Admin')
    password = obj.get('password', '')
    auth = httpx.BasicAuth(user, password) if user or password else None
    kwargs = {'auth': auth, 'headers': {'Accept-Encoding': 'identity'}}
    if timeout is not None:
        kwargs['timeout'] = timeout
    if json is not None:
        kwargs['json'] = json
    # Stream to cap decompressed body; never follow redirects and never use proxies.
    with CLIENT.stream(method, base + path, **kwargs) as response:
        if response.headers.get('content-encoding', 'identity').lower() not in ('identity', ''):
            raise TransportError('Неожиданное сжатие ответа ККМ.')
        payload = bytearray()
        deadline = time.monotonic() + 10
        for chunk in response.iter_bytes():
            if time.monotonic() > deadline:
                raise TransportError('Истекло время чтения ответа ККМ.')
            if len(payload) + len(chunk) > MAX_BODY:
                raise TransportError('Ответ ККМ превышает допустимый размер.')
            payload.extend(chunk)
        headers = {key: value for key, value in response.headers.items()
                   if key.lower() not in ('content-encoding', 'content-length', 'transfer-encoding')}
        return httpx.Response(response.status_code, headers=headers,
                              content=bytes(payload), request=response.request)
