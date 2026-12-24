"""Device monitoring aggregated once per active site."""
from sqlalchemy import and_, case, func

from models import Device, DeviceMonitor, SITE_LINKS, Site, db
from templates.availability.service import SAME_DEVICE

SITE_STATES = {
    'down': ('Есть сбои', 'danger'),
    'waiting': ('Ожидаем сигнал', 'warning text-black'),
    'up': ('На связи', 'success'),
    'off': ('Без мониторинга', 'secondary'),
}


def site_availability(sites):
    links = SITE_LINKS['devices']
    # Ignore stale links after a transfer. Unmonitored devices have no vote.
    state = case(
        (func.count().filter(DeviceMonitor.state == 'down') > 0, 'down'),
        (func.count().filter(DeviceMonitor.state == 'waiting') > 0, 'waiting'),
        (func.count().filter(DeviceMonitor.state == 'up') > 0, 'up'),
        else_='off',
    )
    return sites.filter(Site.archived.is_(False)).outerjoin(
        links, links.c.site_id == Site.id,
    ).outerjoin(
        Device, and_(Device.id == links.c.resource_id, Device.organization_id == Site.organization_id),
    ).outerjoin(DeviceMonitor, SAME_DEVICE).with_entities(
        Site.id.label('site_id'), state.label('state'),
    ).group_by(Site.id).subquery()


def site_counts(sites):
    availability = site_availability(sites)
    rows = db.session.query(availability.c.state, func.count()).group_by(availability.c.state)
    counts = dict(rows.all())
    return {key: counts.get(key, 0) for key in SITE_STATES}
