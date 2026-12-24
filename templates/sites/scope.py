from sqlalchemy import or_

from models import Organization, Site, SITE_LINKS
from templates.base.module_registry import is_module_enabled
from templates.base.requirements import get_current_user_permissions
from templates.roles.permissions import Permissions
from templates.base.organization_utils import selected_organization_scope


def visible_sites():
    organizations, _ = selected_organization_scope()
    return Site.query.filter(Site.organization_id.in_([org.id for org in organizations]))


def search_sites(query, term):
    pattern = f'%{term}%'
    return query.join(Site.organization).filter(or_(
        Site.name.ilike(pattern), Site.city.ilike(pattern), Site.address.ilike(pattern),
        Site.contact_person.ilike(pattern), Site.phone.ilike(pattern), Organization.name.ilike(pattern),
    ))


def sites_for_records(kind, records):
    if not records or Permissions.sites_read not in get_current_user_permissions() or not is_module_enabled('sites'):
        return {}
    # Recheck ownership in case a linked record has moved to another organization.
    owners = {item.id: item.organization_id for item in records}
    table = SITE_LINKS[kind]
    links = visible_sites().join(table, table.c.site_id == Site.id).filter(
        Site.archived.is_(False), table.c.resource_id.in_(owners.keys()),
    ).with_entities(Site.id, Site.name, Site.organization_id, table.c.resource_id).order_by(Site.name)
    result = {}
    for link in links:
        if owners[link.resource_id] == link.organization_id:
            result.setdefault(link.resource_id, []).append(link)
    return result
