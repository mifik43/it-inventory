"""One bounded TCP check of an administrator-approved, saved numeric IP.

No port ranges, DNS resolution, protocol handshakes or credentials. Guacamole
runs separately: a TCP result describes only reachability from the Inventory
app server and does not attest to an authenticated remote session.
"""
import errno
import socket
import time
from datetime import UTC, datetime, timedelta

from sqlalchemy import func

from models import RemoteAccessEvent, db
from templates.devices.remote_networks import (
    NETWORK_ERRORS,
    address_policy,
    configured_networks,
    effective_networks,
)

LABELS = {
    'launch_issued': 'Ссылка Guacamole выдана',
    'gateway_unconfigured': 'Шлюз не настроен',
    'credential_unavailable': 'Не удалось открыть учётные данные',
    'credential_invalid': 'Параметры учётной записи некорректны',
    'launch_failed': 'Не удалось подготовить ссылку запуска',
    'dns_failed': NETWORK_ERRORS['dns_failed'],
    'tcp_open': 'TCP-порт доступен',
    'tcp_refused': 'Узел отказал в TCP-подключении',
    'tcp_timeout': 'Истекло время ожидания TCP',
    'tcp_unreachable': 'Нет маршрута или соединение недоступно',
    'network_unconfigured': 'Диапазоны диагностики не настроены',
    'network_invalid': 'Некорректная настройка диапазонов диагностики',
    'numeric_ip_required': 'Для TCP-проверки нужен IP в профиле (DNS не проверяется)',
    'address_blocked': 'Этот адрес запрещён для диагностики',
    'network_denied': 'IP не входит в разрешённые диапазоны диагностики',
}
PROBE_TIMEOUT = 2.0
PROFILE_COOLDOWN = 15
ACTOR_LIMIT = 10
ACTOR_WINDOW = 60


def now_utc():
    return datetime.now(UTC).replace(tzinfo=None)


def allowed_networks(organization_id=None):
    if organization_id is None:
        return configured_networks()
    return effective_networks(organization_id)


def diagnostic_policy(host, networks, configured_error):
    return address_policy(host, networks, configured_error)


def probe_tcp(host, port, organization_id=None):
    networks, error = allowed_networks(organization_id)
    addr, error = diagnostic_policy(host, networks, error)
    if error:
        return error, None
    started = time.monotonic()
    family = socket.AF_INET if addr.version == 4 else socket.AF_INET6
    endpoint = (str(addr), int(port)) if addr.version == 4 else (str(addr), int(port), 0, 0)
    try:
        with socket.socket(family, socket.SOCK_STREAM) as conn:
            conn.settimeout(PROBE_TIMEOUT)
            conn.connect(endpoint)
        outcome = 'tcp_open'
    except TimeoutError:
        outcome = 'tcp_timeout'
    except OSError as exc:
        outcome = ('tcp_refused' if exc.errno == errno.ECONNREFUSED else
                   'tcp_timeout' if exc.errno == errno.ETIMEDOUT else 'tcp_unreachable')
    return outcome, max(0, round((time.monotonic() - started) * 1000))


def record_event(user, device, endpoint, kind, outcome, duration_ms=None):
    if outcome not in LABELS or kind not in ('launch', 'diagnostic'):
        raise ValueError('Invalid remote event')
    event = RemoteAccessEvent(
        organization_id=device.organization_id, actor_id=user.id, actor=user.username,
        device_id=device.id, device_name=device.name,
        profile_id=endpoint['id'], profile_name=endpoint['name'],
        protocol=endpoint['protocol'], hostname=endpoint['hostname'], port=int(endpoint['port']),
        profile_version=endpoint['version'], kind=kind, outcome=outcome,
        duration_ms=duration_ms, created_at=now_utc(),
    )
    db.session.add(event)
    return event


def rate_limited(actor_id, profile_id):
    """Caller holds the actor and device/profile row locks on PostgreSQL."""
    now = now_utc()
    query = RemoteAccessEvent.query.filter_by(kind='diagnostic')
    if query.filter(RemoteAccessEvent.profile_id == profile_id,
                    RemoteAccessEvent.created_at >= now - timedelta(seconds=PROFILE_COOLDOWN)).first():
        return True
    return query.filter(RemoteAccessEvent.actor_id == actor_id,
                        RemoteAccessEvent.created_at >= now - timedelta(seconds=ACTOR_WINDOW)).count() >= ACTOR_LIMIT


def latest_checks(profile_ids, organization_ids):
    if not profile_ids or not organization_ids:
        return {}
    # Only the newest check per profile within the current organization scope.
    ids = db.session.query(func.max(RemoteAccessEvent.id)).filter(
        RemoteAccessEvent.kind == 'diagnostic',
        RemoteAccessEvent.profile_id.in_(profile_ids),
        RemoteAccessEvent.organization_id.in_(organization_ids),
    ).group_by(RemoteAccessEvent.profile_id).subquery()
    rows = RemoteAccessEvent.query.filter(RemoteAccessEvent.id.in_(db.select(ids.c[0]))).all()
    return {row.profile_id: row for row in rows}
