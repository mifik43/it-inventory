from flask import g
from models import Organization
from templates.base.requirements import get_current_user_permissions
from templates.roles.permissions import Permissions

ALL_ORGANIZATIONS = 'all'


def get_user_visible_organizations(user):
    # кэш на время запроса
    if hasattr(g, '_cached_visible_orgs'):
        return g._cached_visible_orgs

    user_permissions = get_current_user_permissions()  # кэшируется

    if Permissions.organizations_manage_all in user_permissions:
        orgs = Organization.query.all()
        result = [{'id': ALL_ORGANIZATIONS, 'name': 'Все организации'}] + orgs
        g._cached_visible_orgs = result
        return result

    orgs = set()
    main_org = Organization.query.get(user.organization_id)
    if main_org:
        orgs.add(main_org)
        if Permissions.organizations_manage_children in user_permissions:
            orgs.update(get_all_children(main_org))

    result = list(orgs)
    g._cached_visible_orgs = result
    return result
def get_all_children(org):
    result = []
    for child in org.children:
        result.append(child)
        result.extend(get_all_children(child))
    return result

def filter_by_organization(query, model_class, org_id, user_role=None):
    if org_id == ALL_ORGANIZATIONS:
        return query
    if org_id:
        return query.filter(model_class.organization_id == org_id)
    return query.filter(model_class.organization_id.is_(None))