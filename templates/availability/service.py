"""One monitor per enrolled device. All transitions run under a monitor row lock."""
from datetime import datetime, timedelta, timezone
from threading import Thread
from time import sleep

from sqlalchemy import and_, exists, or_

from models import (
    SITE_LINKS,
    Device,
    DeviceMonitor,
    DeviceOutage,
    KKMIncident,
    ProviderOutage,
    ProviderOutageTicket,
    Site,
    Ticket,
    TicketEvent,
    db,
)
from templates.base.module_registry import is_module_enabled
from templates.changes.models import ChangeDeferral
from templates.changes.service import active_deferral, defer_ticket, due_deferrals, matching_deferral, observe_planned, release, suppress_escalation
from templates.helpdesk.scope import RESPONSE_MINUTES, overdue_response
from templates.helpdesk.sla import overdue_resolution, resolution_deadline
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


def linked_ticket(device, outage):
    if outage.ticket_id is None:
        return None
    return Ticket.query.filter_by(id=outage.ticket_id, device_id=device.id,
                                  organization_id=device.organization_id).first()


def report_outage(device, outage, now, *, actor_id=None):
    """One ticket per outage episode; caller owns the outage or monitor row lock."""
    if outage.device_id != device.id or outage.organization_id != device.organization_id:
        raise ValueError('Несогласованный источник аварии')
    if outage.ticket_id is not None:
        # Never overwrite an existing historical reference, even if inconsistent.
        return linked_ticket(device, outage)
    if outage.ended_at is not None or not is_module_enabled('helpdesk'):
        return None
    if actor_id is None and defer_ticket('device', outage, device.id, now):
        return None
    reason = REASONS[outage.reason]
    ticket = Ticket(organization_id=device.organization_id, device_id=device.id, site=active_site(device),
                    title=f'Нет связи · {device.name}'[:200], description=reason,
                    priority='high', created_at=now, updated_at=now,
                    response_due_at=now + timedelta(minutes=RESPONSE_MINUTES['high']),
                    resolution_due_at=resolution_deadline(now, 'high'))
    db.session.add(ticket)
    changes = 'Заявка создана из Центра аварий' if actor_id else 'Мониторинг создал заявку'
    record_event(ticket, TicketEvent(source='monitoring', changes=changes, author_id=actor_id))
    outage.ticket_id = ticket.id
    if actor_id is None:
        release(matching_deferral('device', outage, device.id), now, 'ticket')
    return ticket


def finish_outage(device, now, *, stopped=False):
    # Lock the episode as well as the monitor because an operator may create
    # its ticket while a device reports recovery.
    outage = history(device).filter_by(ended_at=None).with_for_update().one()
    outage.ended_at = now
    outage.stopped = stopped
    release(matching_deferral('device', outage, device.id), now, 'closed')
    if outage.ticket_id:
        ticket = Ticket.query.filter_by(id=outage.ticket_id, organization_id=device.organization_id,
                                        device_id=device.id).with_for_update().first()
        if ticket:
            # Keep the recovery history even after manual resolution, but never
            # claim a stopped monitor recovered and never change ticket status.
            ticket.updated_at = max(ticket.updated_at, now)
            message = 'Мониторинг отключён' if stopped else 'Связь восстановлена'
            record_event(ticket, TicketEvent(source='monitoring', changes=message),
                         notifications=is_module_enabled('helpdesk'))


# Stable event descriptions are durable deduplication keys. No separate schema,
# transient flags or process-local cache: the ticket row serializes all writers.
SLA_ESCALATIONS = {
    'response': 'SLA: просрочен первый ответ по аварии',
    'resolution': 'SLA: просрочено решение аварии',
}


def escalation_exists(message):
    return exists().where(TicketEvent.ticket_id == Ticket.id,
                          TicketEvent.source.in_(('monitoring', 'incident_sla')), TicketEvent.changes == message)


def resume_deferred_devices(now):
    if not enabled() or not is_module_enabled('helpdesk'):
        return
    # Source lock first, deferral lock second, matching receive/manual linkage.
    candidates = [(r.source_id, r.organization_id, r.resource_id)
                  for r in due_deferrals('device', now)]
    for outage_id, org_id, resource_id in candidates:
        current = db.session.query(DeviceMonitor, Device).join(Device, SAME_DEVICE).filter(
            DeviceMonitor.device_id == int(resource_id), DeviceMonitor.organization_id == org_id,
        ).with_for_update().first()
        outage = (history(current[1]).filter_by(id=outage_id).populate_existing().with_for_update().first()
                  if current else None)
        deferred = ChangeDeferral.query.filter_by(source_kind='device', source_id=outage_id).populate_existing().with_for_update().first()
        if deferred and deferred.released_at is None and not active_deferral(deferred, now):
            if not current or not outage or deferred.observed_at != outage.started_at or outage.ended_at is not None or current[0].state != 'down':
                release(deferred, now, 'closed')
            elif outage.ticket_id is not None:
                release(deferred, now, 'linked')
            elif not current[0].auto_ticket:
                release(deferred, now, 'disabled')
            else:
                report_outage(current[1], outage, now)
        db.session.commit()


def check_escalations(now=None):
    """Escalate each overdue SLA once to eligible organization support staff."""
    if not is_module_enabled('monitoring') or not is_module_enabled('helpdesk'):
        return 0
    now = now or utcnow()
    count = 0
    resume_deferred_devices(now)
    if is_module_enabled('sites') and is_module_enabled('providers'):
        from templates.sites.provider_outages import resume_deferred_providers
        resume_deferred_providers(now)
    sources = []
    if enabled():
        sources.append(exists().where(DeviceOutage.ticket_id == Ticket.id,
                       DeviceOutage.organization_id == Ticket.organization_id,
                       DeviceOutage.device_id == Ticket.device_id,
                       Device.id == DeviceOutage.device_id,
                       Device.organization_id == DeviceOutage.organization_id,
                       or_(DeviceOutage.ended_at.isnot(None), ~suppress_escalation(
                           'device', DeviceOutage.id, DeviceOutage.organization_id, DeviceOutage.device_id,
                           now, source_model=DeviceOutage))))
    if is_module_enabled('sites') and is_module_enabled('kkm'):
        sources.append(exists().where(KKMIncident.ticket_id == Ticket.id,
                       KKMIncident.organization_id == Ticket.organization_id,
                       KKMIncident.site_id == Ticket.site_id,
                       or_(KKMIncident.ended_at.isnot(None), ~suppress_escalation(
                           'kkm', KKMIncident.id, KKMIncident.organization_id, KKMIncident.object_id,
                           now, source_model=KKMIncident, kkm_site=KKMIncident.site_id))))
    if is_module_enabled('sites') and is_module_enabled('providers'):
        sources.append(exists().where(ProviderOutageTicket.ticket_id == Ticket.id,
                       ProviderOutageTicket.outage_id == ProviderOutage.id,
                       ProviderOutage.organization_id == Ticket.organization_id,
                       or_(ProviderOutage.ended_at.isnot(None), ~suppress_escalation(
                           'provider', ProviderOutage.id, ProviderOutage.organization_id, ProviderOutage.provider_id,
                           now, source_model=ProviderOutage))))
    if not sources:
        return 0
    linked = or_(*sources)
    thresholds = ((overdue_response, SLA_ESCALATIONS['response']),
                  (overdue_resolution, SLA_ESCALATIONS['resolution']))
    while is_module_enabled('monitoring') and is_module_enabled('helpdesk'):
        rows = Ticket.query.filter(linked, or_(*(
            and_(overdue(now), ~escalation_exists(message))
            for overdue, message in thresholds
        ))).order_by(Ticket.id).limit(100).with_for_update(skip_locked=True).all()
        for ticket in rows:
            # Recheck after the lock: concurrent staff may have resolved the
            # ticket, or another watchdog may already have written the event.
            for overdue, message in thresholds:
                due = Ticket.query.filter(Ticket.id == ticket.id, linked, overdue(now),
                                          ~escalation_exists(message)).first()
                if due is None:
                    continue
                ticket.updated_at = max(ticket.updated_at, now)
                source = 'monitoring' if ticket.device_id is not None else 'incident_sla'
                record_event(ticket, TicketEvent(source=source, changes=message), notify_staff=True)
                count += 1
        db.session.commit()
        if len(rows) < 100:
            break
    return count


def receive(monitor, device, state, now, *, timeout=False):
    if not timeout:
        monitor.last_signal = now
    monitor.deadline = None
    if state == 'down' and monitor.state != 'down':
        outage = DeviceOutage(device_id=device.id, organization_id=device.organization_id,
                              started_at=now, reason='timeout' if timeout else 'reported')
        db.session.add(outage)
        observe_planned('device', outage, device.id, now)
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
                    check_escalations()
                    availability_worker.finish(True)
                except Exception:
                    availability_worker.finish(False)
                    db.session.rollback()
                    app.logger.exception('Ошибка проверки доступности устройств')

    thread = Thread(target=watch, daemon=True, name='device-monitor')
    availability_worker.register(thread)
    thread.start()
