from flask import abort, session
from models import Organization
from models import User
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.roles.permissions import Permissions
ALL_ORGANIZATIONS = 'all'  # Специальное значение для режима "все организации"

def get_user_visible_organizations(user:User):
    """
    Возвращает список организаций, доступных пользователю.
    Для суперадмина добавляется специальный элемент 'Все организации'.
    """
    
    if user is None or not user.is_active:
        return []
    user_permissions = get_current_user_permissions()
    if Permissions.organizations_manage_all in user_permissions:
        orgs = Organization.query.all()
        # Добавляем специальный элемент в начало списка
        return [{'id': ALL_ORGANIZATIONS, 'name': 'Все организации'}] + orgs
    orgs = set()
    main_org = Organization.query.filter_by(id=user.organization_id).first() if user.organization_id is not None else None
    if main_org:
        orgs.add(main_org)

        if Permissions.organizations_manage_children in user_permissions:
            children = get_all_children(main_org)
            orgs.update(children)
    return sorted(orgs, key=lambda org: (org.name, org.id))

def get_all_children(org):
    # Do not recurse forever or grant traversal through corrupted cyclic data.
    visited = {org.id}
    result = []
    pending = list(org.children)
    while pending:
        child = pending.pop()
        if child.id in visited:
            return []
        visited.add(child.id)
        result.append(child)
        pending.extend(child.children)
    return result

def filter_by_organization(query, model_class, org_id):
    """
    Универсальный фильтр для запросов по организации.
    Если org_id == ALL_ORGANIZATIONS, фильтрация не применяется.
    """
    if org_id == ALL_ORGANIZATIONS:
        return query
    if org_id:
        return query.filter(model_class.organization_id == org_id)
    return query.filter(model_class.organization_id.is_(None))


def selected_organization_key(user):
    # A separate browser cookie is never an authorization or selection source.
    # An explicit stale/invalid session is not promoted to all organizations.
    if 'current_org_id' in session:
        return session['current_org_id']
    if user is None:
        return None
    if user.organization_id is None and Permissions.organizations_manage_all in get_current_user_permissions():
        return ALL_ORGANIZATIONS
    return user.organization_id


def selected_organization_scope():
    """Visible organizations narrowed to the active selection, plus the selection key."""
    user = get_current_user()
    global_access = Permissions.organizations_manage_all in get_current_user_permissions()
    organizations = [org for org in get_user_visible_organizations(user) if isinstance(org, Organization)]
    selected = selected_organization_key(user)
    if selected == ALL_ORGANIZATIONS:
        if not global_access:
            abort(403)
    else:
        organizations = [org for org in organizations if str(org.id) == str(selected)]
        if selected is not None and not organizations:
            abort(403)
    return sorted(organizations, key=lambda org: org.name), selected
