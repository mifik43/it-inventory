from datetime import datetime
from sqlalchemy import select

from models import Device, InventoryLine, SITE_LINKS, Site, db
from templates.base.requirements import get_current_user

RESULTS = {'found': 'Найдено', 'missing': 'Не найдено', 'moved': 'Перемещено', 'extra': 'Вне списка'}
LINKS = SITE_LINKS['devices']


def site_devices(site):
    return Device.query.filter(
        Device.organization_id == site.organization_id,
        Device.status != 'Списано',
        Device.id.in_(select(LINKS.c.resource_id).where(LINKS.c.site_id == site.id)),
    )


def snapshot(check, device, expected):
    if expected:
        registered = check.site_name
    else:
        names = db.session.scalars(select(Site.name).join(LINKS).where(
            LINKS.c.resource_id == device.id, Site.organization_id == check.organization_id,
        ).order_by(Site.name))
        registered = ', '.join(names) or None
    return InventoryLine(check_id=check.id, device_number=device.id, expected=expected,
                         name=device.name, serial_number=device.serial_number,
                         status=device.status, location=device.location, expected_site=registered)


def result(check, line):
    if not line.scanned_at:
        return 'missing'
    if line.expected:
        return 'found' if check.site_id == line.actual_site_id else 'moved'
    # Devices added after the snapshot (including retired units) require a separate review.
    if line.expected_site and line.status != 'Списано' and line.expected_site != check.site_name:
        return 'moved'
    return 'extra'


def mark(check, device, site, note):
    line = db.session.get(InventoryLine, (check.id, device.id))
    if line and line.scanned_at:
        raise ValueError('Устройство уже отмечено. Чтобы изменить место, сначала снимите отметку.')
    if len(note) > 500 or '\x00' in note:
        raise ValueError('Сократите комментарий до 500 символов.')
    if not line:
        if site.id != check.site_id:
            raise ValueError('На другом объекте можно отметить только технику из исходного списка.')
        line = snapshot(check, device, False)
        db.session.add(line)
    line.actual_site_id = site.id
    line.actual_site = site.name
    line.scanned_at = datetime.utcnow()
    line.scanned_by = get_current_user().display_name
    line.note = note
    return line


def lines_for(check):
    return InventoryLine.query.filter_by(check_id=check.id).order_by(
        InventoryLine.expected.desc(), InventoryLine.name, InventoryLine.device_number,
    ).all()
