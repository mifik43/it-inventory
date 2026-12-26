"""Server-enforced authority for the global role control plane and user administration."""
import hmac

from flask import abort, g, request, session
from sqlalchemy import false, select

from models import AuditEvent, Permission, Role, RolePermission, User, UserRole, db
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions as P
from templates.roles.catalog import LEGACY_NAMES


def user_right_names(user_id):
    """Read permission names directly, without a stale ORM relationship cache."""
    return set(db.session.scalars(
        select(Permission.name).join(RolePermission, RolePermission.permission_id == Permission.id)
        .join(UserRole, UserRole.role_id == RolePermission.role_id)
        .where(UserRole.user_id == user_id)).all()) - LEGACY_NAMES


def role_right_names(role_id):
    return set(db.session.scalars(select(Permission.name)
        .join(RolePermission, RolePermission.permission_id == Permission.id)
        .where(RolePermission.role_id == role_id)).all()) - LEGACY_NAMES


def lock_admin_changes():
    """Serialize role and user delegation in PostgreSQL before checking authority."""
    db.session.execute(select(Role.id).order_by(Role.id).with_for_update()).all()
    user = get_current_user()
    if not user:
        abort(401)
    # A permission could have changed since the request's decorator ran.
    db.session.refresh(user)
    if not user.is_active:
        abort(401)
    rights = user_right_names(user.id)
    g._cached_permissions = [p for p in P if p.value in rights]
    return rights


def current_right_names():
    return {p.value for p in get_current_user_permissions()} - LEGACY_NAMES


def require_rights(rights, *required):
    if not {p.value for p in required}.issubset(rights):
        abort(403)


def admin_csrf():
    """Dangerous admin changes require a per-session token, not just form origin."""
    expected = session.get('browser_csrf_token', '')
    supplied = request.form.get('csrf_token', '')
    if (not expected or not supplied or not supplied.isascii()
            or len(request.form.getlist('csrf_token')) != 1
            or not hmac.compare_digest(expected, supplied)):
        abort(403)


def user_admin_scope():
    from templates.base.organization_utils import selected_organization_scope, ALL_ORGANIZATIONS
    organizations, selected = selected_organization_scope()
    return organizations, selected == ALL_ORGANIZATIONS


def visible_users():
    organizations, all_mode = user_admin_scope()
    if all_mode:
        return User.query
    ids = [organization.id for organization in organizations]
    return User.query.filter(User.organization_id.in_(ids) if ids else false())


def assignable_roles(rights):
    return [role for role in Role.query.order_by(Role.name, Role.id).all()
            if role_right_names(role.id).issubset(rights)
            and (role.name.casefold() != 'superadmin' or P.organizations_manage_all.value in rights)]


def can_manage_target(target, rights, actor_id=None):
    if actor_id is None:
        actor = get_current_user()
        actor_id = actor.id if actor else None
    if P.users_manage.value not in rights or not actor_id or target.id == actor_id:
        return False
    if not user_right_names(target.id).issubset(rights):
        return False
    # Global authority cannot be reset/deactivated by someone lacking equivalent authority.
    protected = db.session.execute(select(Role.id).join(UserRole, UserRole.role_id == Role.id)
        .where(UserRole.user_id == target.id, db.func.lower(Role.name) == 'superadmin')).first()
    if protected and P.organizations_manage_all.value not in rights:
        return False
    return True


def target_or_404(user_id, rights, *, lock=False):
    query = visible_users().filter_by(id=user_id)
    if lock:
        query = query.with_for_update()
    user = query.first_or_404()
    if not can_manage_target(user, rights):
        abort(403)
    return user


def parse_organization(raw, rights):
    choices, all_mode = user_admin_scope()
    if raw in (None, ''):
        if not all_mode or P.organizations_manage_all.value not in rights:
            abort(403, description='Выберите доступную организацию.')
        return None
    if not isinstance(raw, str) or not raw.isascii() or not raw.isdigit() or len(raw) > 10:
        abort(400)
    org_id = int(raw)
    if org_id not in {o.id for o in choices}:
        abort(403, description='Организация за пределами выбранной области.')
    return org_id


def parse_roles(values, rights):
    if len(values) > 200 or any(not v.isascii() or not v.isdigit() or len(v) > 10 for v in values):
        abort(400)
    ids = [int(value) for value in values]
    if len(set(ids)) != len(ids):
        abort(400)
    allowed = {role.id for role in assignable_roles(rights)}
    if not set(ids).issubset(allowed):
        abort(403, description='Нельзя назначить роль, содержащую недоступные вам права.')
    return ids


def protect_last_superadmin(target, proposed_roles=None, active=True):
    """Retain at least one active account assigned the protected built-in role."""
    role_ids = db.session.scalars(select(Role.id).where(db.func.lower(Role.name) == 'superadmin')).all()
    if not role_ids or not target.is_active:
        return
    assignments = set(db.session.scalars(select(UserRole.role_id).where(UserRole.user_id == target.id)).all())
    if not assignments.intersection(role_ids):
        return
    if active and (proposed_roles is None or set(proposed_roles).intersection(role_ids)):
        return
    # All callers of this function hold the sorted role locks.
    other = db.session.execute(select(User.id).join(UserRole, UserRole.user_id == User.id)
        .where(User.is_active.is_(True), User.id != target.id, UserRole.role_id.in_(role_ids))).first()
    if not other:
        abort(409, description='Нельзя лишить доступа последнего активного SuperAdmin.')


def require_global_role_control(rights):
    require_rights(rights, P.roles_read, P.roles_manage, P.organizations_manage_all)


def editable_role(role_id, rights):
    role = db.session.get(Role, role_id)
    if not role:
        abort(404)
    if role.name.casefold() == 'superadmin':
        abort(403, description='Встроенная роль SuperAdmin защищена. Создайте отдельную роль.')
    if not role_right_names(role.id).issubset(rights):
        abort(403)
    return role


def new_role_rights(form, rights):
    known = {p.name: p for p in P}
    if set(form) - {'name', 'description', 'csrf_token'} - set(known):
        abort(400, description='Неизвестное поле разрешения.')
    permissions = {known[key] for key in form if key in known}
    if {p.value for p in permissions} & LEGACY_NAMES:
        abort(400, description='Устаревшие ключи больше не назначаются.')
    # Legacy clients used "on"; reject mismatched or duplicate checkboxes.
    for p in permissions:
        if len(form.getlist(p.name)) != 1 or form[p.name] not in ('on', p.value):
            abort(400, description='Некорректное значение разрешения.')
    if not {p.value for p in permissions}.issubset(rights):
        abort(403, description='Нельзя выдать разрешение, которого у вас нет.')
    return permissions


def admin_event(resource, record_id, action, organization_id=None):
    """Audit the actor and affected identifiers, not credentials or form contents."""
    actor = get_current_user()
    db.session.add(AuditEvent(organization_id=organization_id, actor_id=actor.id,
                              actor=actor.username, resource=resource, record_id=record_id, action=action))
