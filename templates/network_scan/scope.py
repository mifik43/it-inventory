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


def allowed_target(value, organization_id):
    try:
        net = ipaddress.IPv4Network(value, strict=False)
    except (ValueError, TypeError):
        return None
    if not organization_id or net.num_addresses > 256:
        return None
    for row in WhitelistNetwork.query.filter_by(organization_id=organization_id, is_active=True):
        try:
            approved = ipaddress.IPv4Network(row.network)
            if (approved.num_addresses <= 256 and approved.is_private
                    and net.subnet_of(approved)):
                return str(net.network_address) if net.num_addresses == 1 else str(net)
        except ValueError:
            continue
    return None


def authorize_target(value, organization_id, username, description=''):
    """Add an explicitly approved private IPv4 range for one organization."""
    try:
        network = ipaddress.IPv4Network(value, strict=False)
    except (ValueError, TypeError):
        return None

    address = network.network_address
    last_address = network.broadcast_address
    if (not network.is_private or address.is_loopback or address.is_link_local
            or address.is_multicast or address.is_unspecified or address.is_reserved
            or last_address.is_loopback or last_address.is_link_local
            or last_address.is_multicast or last_address.is_unspecified or last_address.is_reserved
            or network.num_addresses > 256):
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
    return str(network)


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
