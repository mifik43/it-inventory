"""Общие границы инвентаризации: организация, разрешённая сеть и размер задачи."""
import ipaddress

from flask import abort, g, request
from templates.base.database_helper import db
from models import WhitelistNetwork, PasswordEntry, PasswordFolder
from templates.password_manager.access import visible_entries
from templates.roles.permissions import Permissions
from templates.base.organization_utils import get_all_children
from models import Organization
from templates.base.requirements import get_current_user, get_current_user_permissions


def organizations():
    if not hasattr(g, 'scan_organizations'):
        user = get_current_user()
        permissions = get_current_user_permissions()
        if Permissions.organizations_manage_all in permissions:
            result = Organization.query.order_by(Organization.name).all()
        else:
            result = []
            main = db.session.get(Organization, user.organization_id) if user and user.organization_id else None
            if main:
                result.append(main)
                if Permissions.organizations_manage_children in permissions:
                    result.extend(get_all_children(main))
            result = sorted({org.id: org for org in result}.values(), key=lambda org: org.name)
        g.scan_organizations = result
    return g.scan_organizations


def scoped(model):
    return model.query.filter(model.organization_id.in_([org.id for org in organizations()]))


def selected_org():
    value = request.form.get('organization_id', type=int)
    if value not in {org.id for org in organizations()}:
        abort(400, 'Выберите доступную организацию')
    return value


# Only explicitly private IPv4 LANs. ipaddress.is_private also includes
# loopback, link-local, documentation and various special-use addresses.
PRIVATE_LANS = tuple(ipaddress.IPv4Network(cidr) for cidr in (
    '10.0.0.0/8', '172.16.0.0/12', '192.168.0.0/16',
))


def private_scan_network(value):
    """Parse a single IPv4 host or canonical subnet of at most 256 addresses.

    A CIDR with host bits set is rejected rather than silently broadened.
    The same parser applies to submitted targets and saved permissions.
    """
    if not isinstance(value, str) or not value:
        return None
    try:
        network = ipaddress.IPv4Network(value, strict=True)
    except (ValueError, TypeError):
        return None
    if network.prefixlen < 24 or not any(network.subnet_of(lan) for lan in PRIVATE_LANS):
        return None
    return network


def usable_networks(organization_id):
    return [row for row in WhitelistNetwork.query.filter_by(
        organization_id=organization_id, is_active=True
    ).order_by(WhitelistNetwork.network) if private_scan_network(row.network)]


def can_register_network():
    return Permissions.security_scan_whitelist in get_current_user_permissions()


def allowed_target(value, organization_id):
    net = private_scan_network(value)
    if not net or not organization_id:
        return None
    for row in usable_networks(organization_id):
        approved = private_scan_network(row.network)
        if net.subnet_of(approved):
            return str(net.network_address) if net.num_addresses == 1 else str(net)
    return None


def authorize_target(value, organization_id, username, description=''):
    """Add/reactivate a private IPv4 scope only with explicit whitelist rights."""
    if not can_register_network() or organization_id not in {org.id for org in organizations()}:
        abort(403)
    network = private_scan_network(value)
    if network is None:
        return None

    existing = WhitelistNetwork.query.filter_by(
        organization_id=organization_id, network=str(network)
    ).first()
    if existing:
        existing.is_active = True
        if description and description.strip():
            existing.description = description.strip()[:200]
    else:
        db_row = WhitelistNetwork(
            organization_id=organization_id,
            network=str(network),
            description=(description.strip()[:200] if description and description.strip()
                         else f'Добавлена администратором {username}')[:200],
            is_active=True,
        )
        from flask import current_app
        db.session.add(db_row)
        current_app.logger.info(
            'Network scan scope added: organization_id=%s network=%s actor=%s',
            organization_id, network, username,
        )
    return str(network.network_address) if network.num_addresses == 1 else str(network)


def resolve_target(value, organization_id, username, allow_register=False, description=''):
    """Prefer an existing organization scope; register only on explicit consent."""
    target = allowed_target(value, organization_id)
    if target:
        return target, False
    if not allow_register:
        return None, False
    target = authorize_target(value, organization_id, username, description)
    return target, bool(target)


def vault_choices(org_id):
    if Permissions.password_manager_read not in get_current_user_permissions():
        return {}
    rows = visible_entries(get_current_user()).filter(PasswordFolder.organization_id == org_id)
    return dict(rows.with_entities(PasswordEntry.id, PasswordEntry.name).order_by(PasswordEntry.name).all())
