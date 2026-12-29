"""Per-request source access; linked labels never persist after a source moves or permission is lost."""
from flask import abort
from sqlalchemy import and_, exists, select
from sqlalchemy.orm import aliased

from models import (
    SITE_LINKS,
    Device,
    DeviceMonitor,
    IpSubnet,
    KKMIncident,
    KKMRegistryObject,
    KKMRegistryState,
    Provider,
    ProviderOutage,
    Site,
    db,
)
from templates.availability.service import enabled as monitoring_enabled
from templates.availability.service import utcnow
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user_permissions
from templates.cmdb.graph import MAX_ITEMS
from templates.cmdb.models import CmdbItem
from templates.kkm.kkm_config import RegistryError, _read_selected
from templates.providers.providers import (
    is_provider_superadmin,
    provider_organization_ids,
)
from templates.roles.permissions import Permissions as P

LABELS = {'service': 'ИТ-сервис', 'device': 'Устройство', 'provider': 'Провайдер',
          'site': 'Объект', 'network': 'Подсеть IPAM', 'kkm': 'Объект ККМ'}
MODELS = {'device': Device, 'provider': Provider, 'site': Site, 'network': IpSubnet}
REQUIRED = {
    'device': ({P.devices_read}, ('devices',)),
    'provider': ({P.providers_read}, ('providers',)),
    'site': ({P.sites_read}, ('sites',)),
    'network': ({P.devices_read, P.ipam_read}, ('devices', 'ipam')),
    # KKM's underlying registry is global, not an ordinary org module. Require
    # the existing global registry authorization AND a real unambiguous site link.
    'kkm': ({P.kkm_read, P.organizations_manage_all, P.sites_read}, ('kkm', 'sites')),
}


def allowed_kinds(oid):
    permissions = set(get_current_user_permissions())
    kinds = ['service']
    for kind, (rights, modules) in REQUIRED.items():
        if rights <= permissions and all(is_module_enabled(module) for module in modules):
            if kind == 'provider' and not is_provider_superadmin() and oid not in provider_organization_ids():
                continue
            kinds.append(kind)
    return kinds


def organization(oid):
    orgs = selected_organization_scope()[0]
    org = next((o for o in orgs if o.id == oid), None)
    if org is None:
        abort(404)
    return org


def kkm_owned(oid):
    links = SITE_LINKS['kkm']
    other = links.alias('cmdb_other_kkm_link')
    other_site = aliased(Site)
    # Do not publish registry mappings with no active site or ambiguous owners.
    return (db.session.query(KKMRegistryObject.object_id.label('id'))
            .filter(exists(select(links.c.resource_id).join(Site, Site.id == links.c.site_id).where(
                links.c.resource_id == KKMRegistryObject.object_id, Site.organization_id == oid,
                Site.archived.is_(False))),
                ~exists(select(other.c.resource_id).join(other_site, other_site.id == other.c.site_id).where(
                    other.c.resource_id == KKMRegistryObject.object_id, other_site.organization_id != oid)),
                exists(select(KKMRegistryState.id).where(KKMRegistryState.id == 1,
                                                       KKMRegistryState.initialized.is_(True)))))


def source_query(kind, oid):
    if kind not in allowed_kinds(oid) or kind == 'service':
        abort(403)
    if kind == 'kkm':
        return kkm_owned(oid)
    model = MODELS[kind]
    query = db.session.query(model.id, model.name).filter(model.organization_id == oid)
    if kind == 'site':
        query = query.filter(model.archived.is_(False))
    return query


def kkm_labels(ids):
    """Bounded read of exact authorized IDs, no poll, no lazy legacy import, no secrets returned."""
    if not ids:
        return {}
    try:
        return {obj['id']: obj['name'][:200] for obj in _read_selected(db.session, ids)}
    except RegistryError:
        # Fail closed; do not show encrypted values/host or error strings.
        return {}


def visible_items(oid):
    # Entire per-organization graph is capped at create-time; one SELECT for
    # nodes, one per eligible source type. Never instantiate full source rows.
    kinds = allowed_kinds(oid)
    items = CmdbItem.query.filter_by(organization_id=oid).filter(CmdbItem.kind.in_(kinds)).order_by(CmdbItem.id).limit(MAX_ITEMS+1).all()
    if len(items) > MAX_ITEMS:
        abort(409, description='Карта превысила допустимый размер.')
    labels = {}
    result = {}
    for kind in kinds:
        relevant = [item for item in items if item.kind == kind]
        if kind == 'service':
            for item in relevant:
                result[item.id] = {'id': item.id, 'name': item.name, 'kind': kind}
            continue
        ids = [getattr(item, kind + '_id') for item in relevant]
        if not ids:
            continue
        query = source_query(kind, oid)
        column = KKMRegistryObject.object_id if kind == 'kkm' else MODELS[kind].id
        rows = query.filter(column.in_(ids)).all()
        labels = kkm_labels([row.id for row in rows]) if kind == 'kkm' else dict(rows)
        for item in relevant:
            source_id = getattr(item, kind + '_id')
            if source_id in labels:
                result[item.id] = {'id': item.id, 'name': labels[source_id], 'kind': kind, 'source_id': source_id}
    return result



def stale_items(oid):
    """Only links definitely outside their old owner; never permission-hidden valid nodes."""
    kinds = [kind for kind in allowed_kinds(oid) if kind != 'service']
    items = (CmdbItem.query.filter_by(organization_id=oid)
             .filter(CmdbItem.kind.in_(kinds)).order_by(CmdbItem.id).limit(MAX_ITEMS+1).all())
    if len(items) > MAX_ITEMS:
        abort(409, description='Карта превысила допустимый размер.')
    result = []
    for kind in kinds:
        relevant = [item for item in items if item.kind == kind]
        if not relevant:
            continue
        ids = [getattr(item, kind + '_id') for item in relevant]
        column = KKMRegistryObject.object_id if kind == 'kkm' else MODELS[kind].id
        # An uninitialized registry is not evidence that a link is stale.
        if kind == 'kkm' and not KKMRegistryState.query.filter_by(id=1, initialized=True).first():
            continue
        valid = {row[0] for row in source_query(kind, oid).filter(column.in_(ids)).all()}
        for entry in relevant:
            if getattr(entry, kind + '_id') not in valid:
                result.append({'id': entry.id, 'kind': kind})
    return sorted(result, key=lambda row: row['id'])


def observations(oid, nodes):
    """Current stored facts only. Never fetch network status or infer root cause."""
    if P.monitoring_read not in get_current_user_permissions() or not monitoring_enabled():
        return {}
    facts = {}
    devices = {node['source_id']: nid for nid, node in nodes.items() if node['kind'] == 'device'}
    providers = {node['source_id']: nid for nid, node in nodes.items() if node['kind'] == 'provider'}
    kkms = {node['source_id']: nid for nid, node in nodes.items() if node['kind'] == 'kkm'}
    if devices:
        for did, state, deadline in db.session.query(DeviceMonitor.device_id, DeviceMonitor.state, DeviceMonitor.deadline).filter(
                DeviceMonitor.organization_id == oid, DeviceMonitor.device_id.in_(devices)):
            text = {'down': 'Агент: нет связи', 'up': 'Агент: на связи', 'waiting': 'Агент: ожидает сигнал'}.get(state)
            if state == 'up' and (deadline is None or deadline < utcnow()):
                text = 'Агент: сигнал устарел'
            if text:
                facts[devices[did]] = text
    if providers and P.sites_read in get_current_user_permissions() and is_module_enabled('sites'):
        for pid, in db.session.query(ProviderOutage.provider_id).filter(ProviderOutage.organization_id == oid,
                ProviderOutage.provider_id.in_(providers), ProviderOutage.ended_at.is_(None)):
            facts[providers[pid]] = 'Открытый простой канала'
    if kkms:
        for kid, in db.session.query(KKMIncident.object_id).join(Site, Site.id == KKMIncident.site_id).join(
                SITE_LINKS['kkm'], and_(SITE_LINKS['kkm'].c.site_id == Site.id,
                                       SITE_LINKS['kkm'].c.resource_id == KKMIncident.object_id)).filter(
                KKMIncident.organization_id == oid, KKMIncident.object_id.in_(kkms),
                KKMIncident.ended_at.is_(None), Site.organization_id == oid, Site.archived.is_(False)):
            facts[kkms[kid]] = 'Открытый инцидент ответа ККМ'
    return facts
