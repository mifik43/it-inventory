"""One monitor per enrolled device. All transitions run under a monitor row lock."""
from datetime import datetime, timedelta, timezone
from threading import Thread
from time import sleep

from sqlalchemy import and_

from models import Device, DeviceMonitor, DeviceOutage, SITE_LINKS, Site, Ticket, TicketEvent, db
from templates.base.module_registry import is_module_enabled
from templates.helpdesk.scope import OPEN, RESPONSE_MINUTES
from templates.helpdesk.sla import resolution_deadline
from templates.helpdesk.workflow import record_event
from templates.monitoring.health_state import availability_worker

STATES = {'down': 'Нет связи', 'up': 'На связи', 'waiting': 'Ожидаем сигнал'}
REASONS = {'timeout': 'Истёк срок ожидания сигнала', 'reported': 'Источник сообщил об аварии'}
SAME_DEVICE = and_(DeviceMonitor.device_id == Device.id, DeviceMonitor.organization_id == Device.organization_id)


def utcnow():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def enabled():
    return is_module_enabled('monitoring') and is_module_enabled('devices')


def history(device):
    return DeviceOutage.query.filter_by(device_id=device.id, organization_id=device.organization_id)


def active_site(device):
    if is_module_enabled('sites'):
        links = SITE_LINKS['devices']
        sites = Site.query.join(links, links.c.site_id == Site.id).filter(
            links.c.resource_id == device.id, Site.organization_id == device.organization_id,
            Site.archived.is_(False),
        ).limit(2).all()
        if len(sites) == 1:
            return sites[0]


def report_outage(device, outage, now):
    # Reuse an unresolved ticket when a device repeatedly loses and regains connectivity.
    previous = history(device).filter(DeviceOutage.ticket_id.isnot(None)).order_by(
        DeviceOutage.id.desc()).first()
    ticket = None
    if previous:
        ticket = Ticket.query.filter_by(id=previous.ticket_id, device_id=device.id,
                                        organization_id=device.organization_id).filter(
            Ticket.status.in_(OPEN)).with_for_update().first()
    reason = REASONS[outage.reason]
    if ticket is None:
        ticket = Ticket(organization_id=device.organization_id, device_id=device.id, site=active_site(device),
                        title=f'Нет связи · {device.name}'[:200], description=reason,
                        priority='high', created_at=now,
                        response_due_at=now + timedelta(minutes=RESPONSE_MINUTES['high']),
                        resolution_due_at=resolution_deadline(now, 'high'))
        db.session.add(ticket)
        changes = 'Мониторинг создал заявку'
    else:
        changes = 'Повторная потеря связи. ' + reason
    ticket.updated_at = now
    record_event(ticket, TicketEvent(source='monitoring', changes=changes))
    outage.ticket_id = ticket.id


def finish_outage(device, now, *, stopped=False):
    outage = history(device).filter_by(ended_at=None).one()
    outage.ended_at = now
    outage.stopped = stopped
    if outage.ticket_id and is_module_enabled('helpdesk'):
        ticket = Ticket.query.filter_by(id=outage.ticket_id, organization_id=device.organization_id,
                                        device_id=device.id).with_for_update().first()
        if ticket and ticket.status in OPEN:
            ticket.updated_at = now
            message = 'Мониторинг отключён' if stopped else 'Связь восстановлена'
            record_event(ticket, TicketEvent(source='monitoring', changes=message))


def receive(monitor, device, state, now, *, timeout=False):
    if not timeout:
        monitor.last_signal = now
    monitor.deadline = None
    if state == 'down' and monitor.state != 'down':
        outage = DeviceOutage(device_id=device.id, organization_id=device.organization_id,
                              started_at=now, reason='timeout' if timeout else 'reported')
        db.session.add(outage)
        if monitor.auto_ticket and is_module_enabled('helpdesk'):
            report_outage(device, outage, now)
    if state == 'up':
        if monitor.state == 'down':
            finish_outage(device, now)
        if monitor.timeout_minutes:
            monitor.deadline = now + timedelta(minutes=monitor.timeout_minutes)
    monitor.state = state


def check_timeouts():
    """Skip rows already processed by an HTTP request or another worker."""
    count = 0
    now = utcnow()
    while enabled():
        rows = db.session.query(DeviceMonitor, Device).join(Device, SAME_DEVICE).filter(
            DeviceMonitor.deadline <= now,
        ).order_by(DeviceMonitor.deadline).limit(100).with_for_update(skip_locked=True).all()
        for monitor, device in rows:
            receive(monitor, device, 'down', now, timeout=True)
        db.session.commit()
        count += len(rows)
        if len(rows) < 100:
            break
    return count


def start_watchdog(app):
    if not app.config['MONITOR_WATCHDOG']:
        return

    def watch():
        while True:
            sleep(60)
            with app.app_context():
                try:
                    availability_worker.begin()
                    check_timeouts()
                    availability_worker.finish(True)
                except Exception:
                    availability_worker.finish(False)
                    db.session.rollback()
                    app.logger.exception('Ошибка проверки доступности устройств')

    thread = Thread(target=watch, daemon=True, name='device-monitor')
    availability_worker.register(thread)
    thread.start()
