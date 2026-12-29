"""Role definitions are global. User administration is organization scoped."""
from flask import abort
from models import Organization, Role, User
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions


def global_scope():
    return Permissions.organizations_manage_all in get_current_user_permissions()


def organizations():
    from templates.base.organization_utils import get_user_visible_organizations
    if global_scope():
        return Organization.query
    ids = [org.id for org in get_user_visible_organizations(get_current_user())]
    return Organization.query.filter(Organization.id.in_(ids))


def users():
    if global_scope():
        return User.query
    return User.query.filter(User.organization_id.in_(organizations().with_entities(Organization.id)))


def may_delegate_role(role):
    # Some legacy sections additionally recognize administrator names.
    if role.name.strip().casefold() in {'admin', 'superadmin'}:
        return set(get_current_user_permissions()) == set(Permissions)
    return True


def assignable_roles():
    allowed = {p.value for p in get_current_user_permissions()}
    return [role for role in Role.query.all() if may_delegate_role(role) and all(p.name in allowed for p in role.permissions)]


def validate_assignment(org, roles):
    if org:
        if not org.isdecimal() or not organizations().filter_by(id=int(org)).first():
            abort(403)
    elif not global_scope():
        abort(403)
    if not set(roles) <= {str(role.id) for role in assignable_roles()}:
        abort(403)


def managed_user(user_id):
    from templates.roles.database_roles import read_roles_for_user
    from templates.base.database_helper import db
    from templates.roles.permissions import Role as DomainRole
    user = users().filter_by(id=user_id).first_or_404()
    roles = read_roles_for_user(user.id, db=db.session)
    if not all(may_delegate_role(role) for role in roles):
        abort(403)
    current = DomainRole.get_effective_permissions(roles)
    if not current.issubset(get_current_user_permissions()):
        abort(403)
    return user
