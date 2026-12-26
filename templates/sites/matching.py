"""Conservative location hints. Never change record ownership or merge records."""
from flask import current_app
from itsdangerous import URLSafeTimedSerializer

from models import Device, Organization, Provider, Site, SoftwareCube, GuestWifi, SITE_LINKS, db
from templates.base.requirements import get_current_user
from templates.kkm.kkm_config import registry_location_metadata, RegistryError
from templates.providers.organization_match import city_key, clean, digest, entity_index, entity_key
from templates.sites.resources import available, source_query
from templates.warehouse.scope import tracked_devices

MAX_ROWS = 1000
MODEL_FIELDS = {
    'devices': (Device.id, Device.name, Device.location),
    'providers': (Provider.id, Provider.name, Provider.city, Provider.site, Provider.object_location, Provider.address),
    'cubes': (SoftwareCube.id, SoftwareCube.name, SoftwareCube.city, SoftwareCube.object_location),
    'guest_wifi': (GuestWifi.id, GuestWifi.ssid, GuestWifi.city),
}
MODELS = {'devices': Device, 'providers': Provider, 'cubes': SoftwareCube, 'guest_wifi': GuestWifi}


def signer():
    return URLSafeTimedSerializer(current_app.secret_key, salt='site-location-hints-v1')


def _reason(site, row):
    city, name, address = city_key(site.city), clean(site.name), clean(site.address)
    names = {name, address} - {''}
    if row['city'] and city != row['city']:
        return None
    # Provider, KKM and Wi-Fi have a city field: missing city is not a match.
    if row['requires_city'] and (not city or city != row['city']):
        return None
    if row['address'] and address and row['address'] != address:
        return None
    if row['address'] and address == row['address']:
        return 'Точное совпадение адреса и города'
    if names.intersection(row['locations']):
        return ('Точное совпадение площадки и города' if row['city']
                else 'Точное место установки в этой организации')
    return None


def _rows(site, kind):
    if kind == 'kkm':
        # No raw registry credentials or cached error payloads.
        metadata = registry_location_metadata(db.session) or []
        entities = entity_index(Organization.query.all())
        for row in metadata:
            if entities.get(entity_key(row.get('legal_entity')), set()) != {site.organization_id}:
                continue
            yield dict(id=str(row['id']), name=row.get('name') or str(row['id']), city=city_key(row.get('city')),
                       address=clean(row.get('address')), locations=[clean(row.get('name'))],
                       requires_city=True)
        return
    query = source_query(site, kind).with_entities(*MODEL_FIELDS[kind])
    if kind == 'devices':
        query = query.filter(Device.id.not_in(tracked_devices()))
    for r in query.order_by(MODEL_FIELDS[kind][0]).limit(MAX_ROWS + 1):
        if kind == 'providers':
            yield dict(id=r.id, name=r.name, city=city_key(r.city), address=clean(r.address),
                       locations=[clean(r.site), clean(r.object_location)], requires_city=True)
        elif kind == 'devices':
            yield dict(id=r.id, name=r.name, city='', address='', locations=[clean(r.location)], requires_city=False)
        elif kind == 'cubes':
            yield dict(id=r.id, name=r.name, city=city_key(r.city), address='', locations=[clean(r.object_location)],
                       requires_city=True)
        else:
            yield dict(id=r.id, name=r.ssid or 'Wi-Fi', city=city_key(r.city), address='',
                       locations=[clean(r.ssid)], requires_city=True)


def hints(site, kind_filter=None):
    """Only explicit same-organization matches. Ambiguous hints cannot be applied."""
    peers = Site.query.filter_by(organization_id=site.organization_id).order_by(Site.id).all()
    duplicate_sites = [p for p in peers if p.id != site.id and (
        clean(p.name) == clean(site.name) or (city_key(site.city) and city_key(p.city) == city_key(site.city)
                                               and clean(site.address) and clean(p.address) == clean(site.address)))]
    result, omitted = [], []
    for kind in (*MODEL_FIELDS, 'kkm'):
        if (kind_filter is not None and kind != kind_filter) or not available(kind):
            continue
        table = SITE_LINKS[kind]
        links = {}
        # Only same-org names may appear in the preview. Conflicting links
        # on KKM are flagged by count without revealing other organizations.
        link_query = db.session.query(table.c.resource_id, table.c.site_id).join(Site, Site.id == table.c.site_id)
        if kind != 'kkm':
            link_query = link_query.filter(Site.organization_id == site.organization_id)
        for rid, sid in link_query:
            links.setdefault(rid, set()).add(sid)
        try:
            rows = list(_rows(site, kind))
        except RegistryError:
            omitted.append(kind)
            continue
        if len(rows) > MAX_ROWS:
            omitted.append(kind)
            continue
        for row in rows:
            reason = _reason(site, row)
            if not reason or site.id in links.get(row['id'], set()):
                continue
            matching = [p for p in peers if _reason(p, row)]
            conflicting = bool(links.get(row['id'])) or len(matching) != 1
            fingerprint = digest([site.id, site.organization_id, clean(site.name), city_key(site.city), clean(site.address),
                                  row, [p.id for p in matching], sorted(links.get(row['id'], set()))])
            token = None
            if not conflicting:
                token = signer().dumps({'actor': get_current_user().id, 'site': site.id, 'kind': kind,
                                        'id': row['id'], 'fingerprint': fingerprint})
            result.append(dict(kind=kind, id=row['id'], name=row['name'], reason=reason,
                               conflict=conflicting, token=token, fingerprint=fingerprint))
    return result, duplicate_sites, omitted
