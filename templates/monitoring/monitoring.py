import time
from datetime import UTC, datetime, timedelta
import platform
import os
import socket

import psutil
from flask import Blueprint, render_template, jsonify, session, request
from templates.base.database_helper import db
from templates.base.requirements import permissions_required, permissions_required_all, login_required, get_current_user, get_current_user_permissions
from templates.base.module_registry import is_module_enabled
from templates.monitoring.health import health_snapshot
from templates.roles.permissions import Permissions
from models import User, LoginSession, Role, UserRole, Organization, AuditEvent

bluprint_monitoring_routes = Blueprint('monitoring', __name__, url_prefix='/monitoring')


def get_system_info():
    """Основная информация о системе."""
    boot_time = datetime.fromtimestamp(psutil.boot_time())
    uptime = datetime.now() - boot_time
    days = uptime.days
    hours, remainder = divmod(uptime.seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    return {
        'hostname': socket.gethostname(),
        'platform': platform.system(),
        'platform_release': platform.release(),
        'platform_version': platform.version(),
        'architecture': platform.machine(),
        'processor': platform.processor(),
        'python_version': platform.python_version(),
        'cpu_count': psutil.cpu_count(logical=True),
        'cpu_count_physical': psutil.cpu_count(logical=False),
        'boot_time': boot_time.strftime('%d.%m.%Y %H:%M:%S'),
        'uptime': f'{days}д {hours}ч {minutes}м {seconds}с',
    }


def get_cpu_info():
    """Информация о CPU."""
    cpu_percent = psutil.cpu_percent(interval=0.5)
    per_cpu = psutil.cpu_percent(interval=0.5, percpu=True)
    freq = psutil.cpu_freq()

    load_avg = None
    if hasattr(os, 'getloadavg'):
        try:
            load_avg = os.getloadavg()
        except Exception:
            load_avg = None

    return {
        'percent': cpu_percent,
        'per_cpu': per_cpu,
        'freq_current': round(freq.current, 1) if freq else None,
        'freq_min': round(freq.min, 1) if freq else None,
        'freq_max': round(freq.max, 1) if freq else None,
        'load_avg': [round(x, 2) for x in load_avg] if load_avg else None,
    }


def get_memory_info():
    """Информация о памяти."""
    mem = psutil.virtual_memory()
    swap = psutil.swap_memory()
    return {
        'total': mem.total,
        'available': mem.available,
        'used': mem.used,
        'percent': mem.percent,
        'total_gb': round(mem.total / (1024 ** 3), 2),
        'used_gb': round(mem.used / (1024 ** 3), 2),
        'available_gb': round(mem.available / (1024 ** 3), 2),
        'swap_total_gb': round(swap.total / (1024 ** 3), 2),
        'swap_used_gb': round(swap.used / (1024 ** 3), 2),
        'swap_percent': swap.percent,
    }


def get_disk_info():
    """Информация о дисках."""
    disks = []
    for partition in psutil.disk_partitions(all=False):
        try:
            usage = psutil.disk_usage(partition.mountpoint)
            disks.append({
                'device': partition.device,
                'mountpoint': partition.mountpoint,
                'fstype': partition.fstype,
                'total_gb': round(usage.total / (1024 ** 3), 2),
                'used_gb': round(usage.used / (1024 ** 3), 2),
                'free_gb': round(usage.free / (1024 ** 3), 2),
                'percent': usage.percent,
            })
        except PermissionError:
            continue
    return disks


def get_network_info():
    """Информация о сети."""
    net_io = psutil.net_io_counters()
    return {
        'bytes_sent_gb': round(net_io.bytes_sent / (1024 ** 3), 2),
        'bytes_recv_gb': round(net_io.bytes_recv / (1024 ** 3), 2),
        'packets_sent': net_io.packets_sent,
        'packets_recv': net_io.packets_recv,
        'errors_in': net_io.errin,
        'errors_out': net_io.errout,
    }


def get_top_processes(limit=10):
    """Топ процессов по CPU и памяти."""
    procs = []
    for p in psutil.process_iter(['pid', 'name', 'username', 'cpu_percent', 'memory_percent', 'status']):
        try:
            info = p.info
            info['memory_mb'] = round(p.memory_info().rss / (1024 ** 2), 1)
            procs.append(info)
        except (psutil.NoSuchProcess, psutil.AccessDenied):
            continue

    procs.sort(key=lambda x: (x.get('cpu_percent') or 0), reverse=True)
    return procs[:limit]


def get_active_sessions_data():
    """Unexpired, non-revoked login sessions, grouped by active account.

    This is not a live-presence indicator and does not expose session tokens.
    """
    now = datetime.now(UTC).replace(tzinfo=None)
    valid = (db.session.query(LoginSession.user_id.label('user_id'),
                              db.func.count().label('session_count'),
                              db.func.max(LoginSession.expires_at).label('expires_at'))
             .filter(LoginSession.expires_at > now)
             .group_by(LoginSession.user_id).subquery())
    recent_login = (db.session.query(AuditEvent.actor_id.label('user_id'),
                                     db.func.max(AuditEvent.created_at).label('last_login'))
                    .filter(AuditEvent.resource == 'accounts', AuditEvent.action == 'login')
                    .group_by(AuditEvent.actor_id).subquery())
    rows = (db.session.query(User.id, User.username, User.full_name, Organization.name,
                             valid.c.session_count, valid.c.expires_at, recent_login.c.last_login)
            .join(valid, valid.c.user_id == User.id)
            .outerjoin(Organization, Organization.id == User.organization_id)
            .outerjoin(recent_login, recent_login.c.user_id == User.id)
            .filter(User.is_active.is_(True)).order_by(User.username, User.id).all())
    roles = {}
    if rows:
        role_rows = (db.session.query(UserRole.user_id, Role.name)
                     .join(Role, Role.id == UserRole.role_id)
                     .join(valid, UserRole.user_id == valid.c.user_id)
                     .order_by(Role.name))
        for user_id, role in role_rows:
            roles.setdefault(user_id, []).append(role)
    return [{
        'id': uid,
        'username': username,
        'full_name': full_name or '—',
        'role': ', '.join(roles.get(uid, [])) or '—',
        'organization': organization or '—',
        'last_seen': login.strftime('%d.%m.%Y %H:%M:%S') if login else '—',
        'action': 'Сеанс действителен',
        'session_count': count,
        'expires_at': expires.strftime('%d.%m.%Y %H:%M:%S'),
    } for uid, username, full_name, organization, count, expires, login in rows]


# ========== МАРШРУТЫ ==========

@bluprint_monitoring_routes.route('/')
@permissions_required_all([Permissions.roles_manage, Permissions.organizations_manage_all])
def index():
    """Главная страница мониторинга."""
    return render_template('monitoring/index.html', info=get_system_info())


@bluprint_monitoring_routes.route('/api/summary')
@permissions_required_all([Permissions.roles_manage, Permissions.organizations_manage_all])
def api_summary():
    """Быстрые метрики для автобновления."""
    return jsonify({
        'cpu': get_cpu_info(),
        'memory': get_memory_info(),
        'disks': get_disk_info(),
        'network': get_network_info(),
        'timestamp': datetime.now().strftime('%H:%M:%S'),
    })


@bluprint_monitoring_routes.route('/api/processes')
@permissions_required_all([Permissions.roles_manage, Permissions.organizations_manage_all])
def api_processes():
    """Топ процессов."""
    return jsonify({'processes': get_top_processes(15)})


@bluprint_monitoring_routes.route('/api/sessions')
@permissions_required_all([Permissions.roles_manage, Permissions.organizations_manage_all])
def api_sessions():
    """Активные сессии."""
    return jsonify({'sessions': get_active_sessions_data()})


@bluprint_monitoring_routes.route('/api/full')
@permissions_required_all([Permissions.roles_manage, Permissions.organizations_manage_all])
def api_full():
    """Полная информация."""
    return jsonify({
        'system': get_system_info(),
        'cpu': get_cpu_info(),
        'memory': get_memory_info(),
        'disks': get_disk_info(),
        'network': get_network_info(),
        'processes': get_top_processes(15),
        'sessions': get_active_sessions_data(),
        'timestamp': datetime.now().strftime('%d.%m.%Y %H:%M:%S'),
    })

@bluprint_monitoring_routes.app_context_processor
def dashboard_health_warnings():
    if (request.endpoint in ('index', 'notifications.index')
            and {Permissions.roles_manage, Permissions.organizations_manage_all}.issubset(get_current_user_permissions())
            and is_module_enabled('monitoring')):
        return {'system_health': health_snapshot()}
    return {}


@bluprint_monitoring_routes.get('/health')
@permissions_required_all([Permissions.roles_manage, Permissions.organizations_manage_all])
def health():
    return render_template('monitoring/health.html', snapshot=health_snapshot())


@bluprint_monitoring_routes.get('/api/health')
@permissions_required_all([Permissions.roles_manage, Permissions.organizations_manage_all])
def api_health():
    return jsonify(health_snapshot())
