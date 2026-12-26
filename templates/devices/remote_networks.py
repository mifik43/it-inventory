"""One organization-scoped allowlist for Guacamole grants and TCP diagnostics."""
import socket
from ipaddress import ip_address, ip_network

from flask import abort, current_app, flash, redirect, render_template, request, url_for

from models import (
    AuditEvent,
    Organization,
    RemoteAllowedNetwork,
    RemoteNetworkChange,
    db,
)
from templates.auth import admin_scope
from templates.auth.session_security import browser_csrf_token
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import (
    get_current_user,
    get_current_user_permissions,
    permissions_required_all,
)
from templates.roles.permissions import Permissions as P

MAX_RULES = 64
NETWORK_ADMIN_RIGHTS = (P.devices_manage, P.roles_manage, P.organizations_manage_all, P.remote_networks_manage)
NETWORK_ERRORS = {
    'network_unconfigured': 'Настройте разрешённые подсети организации.',
    'network_invalid': 'Некорректная конфигурация разрешённых подсетей.',
    'network_denied': 'IP не входит в разрешённые подсети организации.',
    'address_blocked': 'Этот адрес запрещён для подключения.',
    'numeric_ip_required': 'Для TCP-проверки нужен IP в профиле (DNS не проверяется).',
    'dns_failed': 'Не удалось разрешить имя узла в разрешённый IP-адрес.',
}
# Common cloud metadata services are never legitimate remote desktop targets.
PROHIBITED_HOSTS = frozenset(map(ip_address, ('100.100.100.200', 'fd00:ec2::254', '168.63.129.16')))


def parse_cidr(value):
    """Strict network boundaries, never an unrestricted IPv4/IPv6 catch-all."""
    if not isinstance(value, str) or not value.isascii() or '/' not in value or len(value) > 49:
        raise ValueError('Укажите подсеть в формате CIDR, например 192.168.10.0/24.')
    network = ip_network(value.strip(), strict=True)
    if not network.prefixlen or '%' in value:
        raise ValueError('Подсеть по умолчанию запрещена; укажите точный диапазон.')
    return network


def configured_networks():
    raw = current_app.config.get('REMOTE_ACCESS_NETWORKS') or current_app.config.get('REMOTE_DIAGNOSTIC_NETWORKS', '')
    if not raw:
        return (), 'network_unconfigured'
    try:
        nets = tuple(dict.fromkeys(parse_cidr(value.strip()) for value in raw.split(',')))
        if not nets or len(nets) > MAX_RULES:
            raise ValueError
        return nets, None
    except (ValueError, AttributeError):
        return (), 'network_invalid'


def effective_networks(organization_id):
    """No inheritance after any explicit rule was created, even if all are disabled."""
    if not organization_id:
        return (), 'network_unconfigured'
    rules = RemoteAllowedNetwork.query.filter_by(organization_id=organization_id).all()
    if not rules:
        return configured_networks()
    try:
        if len(rules) > MAX_RULES:
            raise ValueError
        nets = tuple(parse_cidr(rule.cidr) for rule in rules if rule.is_active)
    except ValueError:
        return (), 'network_invalid'
    return (nets, None) if nets else ((), 'network_unconfigured')


def address_policy(host, networks, configured_error=None):
    if configured_error:
        return None, configured_error
    try:
        addr = ip_address(host)
    except (ValueError, TypeError):
        return None, 'numeric_ip_required'
    if (addr.is_loopback or addr.is_link_local or addr.is_multicast or addr.is_unspecified
            or addr.is_reserved or getattr(addr, 'ipv4_mapped', None) is not None
            or getattr(addr, 'scope_id', None) is not None
            or getattr(addr, 'sixtofour', None) is not None or getattr(addr, 'teredo', None) is not None
            or addr in PROHIBITED_HOSTS):
        return None, 'address_blocked'
    if not any(addr.version == net.version and addr in net for net in networks):
        return None, 'network_denied'
    return addr, None


def _resolve_addresses(host):
    results = socket.getaddrinfo(host, None, family=socket.AF_UNSPEC, type=socket.SOCK_STREAM)
    return {item[4][0] for item in results if item[0] in (socket.AF_INET, socket.AF_INET6)}


def resolve_launch_target(host, organization_id):
    """Pin DNS to one approved numeric address; do not let the gateway resolve it again."""
    networks, error = effective_networks(organization_id)
    if error:
        return None, error
    addr, error = address_policy(host, networks)
    if not error:
        return str(addr), None
    if error != 'numeric_ip_required':
        return None, error
    try:
        addresses = _resolve_addresses(host)
    except (OSError, ValueError):
        return None, 'dns_failed'
    if not addresses or len(addresses) > 64:
        return None, 'dns_failed'
    approved = []
    for candidate in addresses:
        numeric, error = address_policy(candidate, networks)
        if error:
            return None, error
        approved.append(numeric)
    approved.sort(key=lambda ip: (ip.version, int(ip)))
    return str(approved[0]), None


def launch_readiness(host, organization_id):
    """Local validation only: never perform DNS or network requests on list pages."""
    networks, error = effective_networks(organization_id)
    _addr, error = address_policy(host, networks, error)
    if error == 'numeric_ip_required':
        return None  # a hostname can be resolved and pinned when the user explicitly launches
    return NETWORK_ERRORS.get(error)


def can_manage_networks():
    return set(NETWORK_ADMIN_RIGHTS).issubset(get_current_user_permissions())


def _scope():
    return selected_organization_scope()[0]


def _organization(organization_id, *, lock=False):
    if organization_id not in {org.id for org in _scope()}:
        abort(404)
    query = Organization.query.filter_by(id=organization_id)
    if lock:
        query = query.with_for_update()
    return query.first_or_404()


def _validate_form():
    try:
        cidr = str(parse_cidr(request.form.get('cidr', '').strip()))
    except ValueError:
        abort(400, description='Укажите корректную подсеть CIDR без адреса отдельного узла и без /0.')
    label = request.form.get('label', '').strip()
    if len(label) > 150 or any(ord(char) < 32 or ord(char) == 127 for char in label):
        abort(400, description='Проверьте название подсети.')
    return cidr, label


def _write_audit(rule, action, previous_cidr=None, previous_active=None):
    actor = get_current_user()
    db.session.add(RemoteNetworkChange(organization_id=rule.organization_id, rule_id=rule.id,
        actor_id=actor.id, actor=actor.username, action=action, previous_cidr=previous_cidr,
        cidr=rule.cidr, previous_active=previous_active, is_active=rule.is_active, label=rule.label))
    db.session.add(AuditEvent(organization_id=rule.organization_id, actor_id=actor.id, actor=actor.username,
        resource='remote_networks', record_id=rule.id, action='create' if action == 'create' else 'update'))


def _materialize_defaults(organization_id):
    """First change preserves the current inherited configuration instead of silently cutting off offices."""
    if RemoteAllowedNetwork.query.filter_by(organization_id=organization_id).first():
        return False
    networks, error = configured_networks()
    if error:
        return False
    for network in networks:
        rule = RemoteAllowedNetwork(organization_id=organization_id, cidr=str(network), label='Из конфигурации')
        db.session.add(rule)
        db.session.flush()
        _write_audit(rule, 'create')
    return True


def register_network_routes(bp):
    @bp.get('/devices/connections/networks')
    @permissions_required_all(NETWORK_ADMIN_RIGHTS)
    def remote_networks():
        orgs = _scope()
        org_id = request.args.get('organization_id', type=int)
        org = _organization(org_id) if org_id is not None else (orgs[0] if orgs else None)
        rules, history = [], []
        if org:
            rules = RemoteAllowedNetwork.query.filter_by(organization_id=org.id).order_by(RemoteAllowedNetwork.cidr).all()
            history = RemoteNetworkChange.query.filter_by(organization_id=org.id).order_by(
                RemoteNetworkChange.created_at.desc(), RemoteNetworkChange.id.desc()).limit(50).all()
        inherited, config_error = configured_networks()
        return render_template('devices/remote_networks.html', orgs=orgs, organization=org, rules=rules,
                               history=history, inherited=[str(n) for n in inherited], config_error=config_error,
                               network_csrf=browser_csrf_token())

    @bp.post('/devices/connections/networks/<int:organization_id>/add')
    @permissions_required_all(NETWORK_ADMIN_RIGHTS)
    def add_remote_network(organization_id):
        admin_scope.admin_csrf()
        admin_scope.require_rights(admin_scope.lock_admin_changes(), *NETWORK_ADMIN_RIGHTS)
        _organization(organization_id, lock=True)
        cidr, label = _validate_form()
        copied_defaults = _materialize_defaults(organization_id)
        existing = RemoteAllowedNetwork.query.filter_by(organization_id=organization_id, cidr=cidr).first()
        if existing:
            # A copied default may already contain the selected subnet; keep it explicit.
            if copied_defaults:
                existing.label = label
                existing.version += 1
                from datetime import UTC, datetime
                existing.updated_at = datetime.now(UTC).replace(tzinfo=None)
                _write_audit(existing, 'update', existing.cidr, True)
            else:
                abort(409, description='Подсеть уже существует; отредактируйте или включите её.')
        else:
            if RemoteAllowedNetwork.query.filter_by(organization_id=organization_id).count() >= MAX_RULES:
                abort(409, description='Не более 64 подсетей на организацию.')
            rule = RemoteAllowedNetwork(organization_id=organization_id, cidr=cidr, label=label)
            db.session.add(rule)
            db.session.flush()
            _write_audit(rule, 'create')
        db.session.commit()
        flash('Подсеть сохранена.', 'success')
        return redirect(url_for('devices.remote_networks', organization_id=organization_id), code=303)

    @bp.post('/devices/connections/networks/<int:organization_id>/<int:rule_id>/edit')
    @permissions_required_all(NETWORK_ADMIN_RIGHTS)
    def edit_remote_network(organization_id, rule_id):
        admin_scope.admin_csrf()
        admin_scope.require_rights(admin_scope.lock_admin_changes(), *NETWORK_ADMIN_RIGHTS)
        _organization(organization_id, lock=True)
        rule = RemoteAllowedNetwork.query.filter_by(organization_id=organization_id, id=rule_id).with_for_update().first_or_404()
        if request.form.get('version', type=int) != rule.version:
            abort(409, description='Правило изменилось; обновите страницу.')
        cidr, label = _validate_form()
        if request.form.get('is_active') not in ('0', '1'):
            abort(400, description='Укажите статус правила.')
        enabled = request.form['is_active'] == '1'
        duplicate = RemoteAllowedNetwork.query.filter_by(organization_id=organization_id, cidr=cidr).filter(
            RemoteAllowedNetwork.id != rule.id).first()
        if duplicate:
            abort(409, description='Такая подсеть уже существует.')
        before_cidr, before_active = rule.cidr, rule.is_active
        rule.cidr, rule.label, rule.is_active = cidr, label, enabled
        rule.version += 1
        from templates.devices.diagnostics import now_utc
        rule.updated_at = now_utc()
        _write_audit(rule, 'update' if enabled == before_active else 'enable' if enabled else 'disable',
                     before_cidr, before_active)
        db.session.commit()
        flash('Подсеть обновлена.', 'success')
        return redirect(url_for('devices.remote_networks', organization_id=organization_id), code=303)
