"""Management indicators from recorded evidence; no invented uptime or site costs."""
from datetime import datetime, timedelta, timezone

from flask import abort
from sqlalchemy import case, func

from models import Device, DeviceMonitor, DeviceOutage, InternalExpense, Organization, Site, SITE_LINKS, Ticket, db
from templates.availability.routes import can_read as monitor_access
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user_permissions
from templates.expenses.routes import org_scope, period, money
from templates.helpdesk.scope import is_staff, visible_tickets, OPEN, overdue_response
from templates.helpdesk.sla import resolution_filters
from templates.kkm.kkm_config import RegistryError, registry_location_metadata
from templates.kkm.uptime import statistics
from templates.roles.permissions import Permissions as P
from templates.sites.resources import available
from templates.sites.provider_outages import summary as provider_summary

PERIODS = {'7d': 7, '30d': 30}


def financial_summary(org_ids, month):
    permissions = set(get_current_user_permissions())
    if not permissions.intersection({P.expenses_view, P.expenses_manage}) or not is_module_enabled('expenses'):
        return None
    ids = {oid for (oid,) in org_scope().with_entities(Organization.id)}
    # Finance has its own organization boundary (including local managers).
    ids.intersection_update(org_ids)
    rows = db.session.query(InternalExpense.organization_id, func.count(), func.sum(InternalExpense.amount_kopecks)) \
        .filter(InternalExpense.month == month, InternalExpense.organization_id.in_(ids)) \
        .group_by(InternalExpense.organization_id)
    values = {oid: {'records': count, 'total': int(total)} for oid, count, total in rows}
    return {oid: values.get(oid, {'records': 0, 'total': None}) for oid in ids}


def kkm_summary(org_ids, report_period):
    if not available('kkm'):
        return None, False
    table = SITE_LINKS['kkm']
    # KKM identifiers have no organization FK; count only explicit, active site links.
    owners = {}
    for key, oid in db.session.query(table.c.resource_id, Site.organization_id).join(
            Site, Site.id == table.c.site_id).filter(Site.archived.is_(False)):
        owners.setdefault(key, set()).add(oid)
    result = {oid: {'linked': 0, 'observed': 0, 'ambiguous': 0, 'points': 0, 'seconds': 0}
              for oid in org_ids}
    try:
        metadata = registry_location_metadata(db.session)
        if metadata is None:
            return result, False
    except RegistryError:
        return result, False
    known = {str(r['id']) for r in metadata}
    # The existing uptime calculation measures recorded offline intervals and
    # excludes gaps longer than 30 minutes. Never present it as 24x7 SLA.
    summary, _, _ = statistics(report_period) if any(
        oid in result for owned in owners.values() for oid in owned
    ) else ({}, {}, {})
    for key, owned in owners.items():
        for oid in owned.intersection(result):
            row = result[oid]
            if len(owned) != 1:
                row['ambiguous'] += 1
                continue
            row['linked'] += 1
            evidence = summary.get(key) if key in known else None
            if evidence and evidence['total_points']:
                row['observed'] += 1
                row['points'] += evidence['total_points']
                row['seconds'] += evidence['downtime_sec']
    return result, True


def device_summary(org_ids, start, now):
    if not monitor_access():
        return None
    # Separate network/device monitoring evidence; it does not prove an ISP outage.
    rows = db.session.query(DeviceMonitor.organization_id, func.count(), func.count(DeviceMonitor.last_signal)).join(
        Device, (Device.id == DeviceMonitor.device_id) & (Device.organization_id == DeviceMonitor.organization_id)
    ).filter(DeviceMonitor.organization_id.in_(org_ids)).group_by(DeviceMonitor.organization_id)
    result = {oid: {'monitored': count, 'signalled': signals, 'outages': 0, 'seconds': 0}
              for oid, count, signals in rows}
    for outage in db.session.query(DeviceOutage.organization_id, DeviceOutage.started_at, DeviceOutage.ended_at).join(
            Device, (Device.id == DeviceOutage.device_id) & (Device.organization_id == DeviceOutage.organization_id)
    ).filter(DeviceOutage.organization_id.in_(org_ids), DeviceOutage.started_at < now,
             (DeviceOutage.ended_at.is_(None)) | (DeviceOutage.ended_at > start)):
        row = result.setdefault(outage.organization_id, {'monitored': 0, 'signalled': 0, 'outages': 0, 'seconds': 0})
        duration = (min(outage.ended_at or now, now) - max(start, outage.started_at)).total_seconds()
        if duration > 0:
            row['outages'] += 1
            row['seconds'] += int(duration)
    return result


def support_summary(org_ids, start, now):
    if not is_staff() or not is_module_enabled('helpdesk'):
        return None
    query = visible_tickets().filter(Ticket.organization_id.in_(org_ids))
    # Workload currently open; SLA results among tickets created in selected interval.
    created = (Ticket.created_at >= start) & (Ticket.created_at <= now)
    resolved = resolution_filters(now)
    def count_if(condition):
        return func.sum(case((condition, 1), else_=0))
    rows = query.with_entities(
        Ticket.organization_id, func.count(),
        count_if(created), count_if(Ticket.status.in_(OPEN)),
        count_if(overdue_response(now)), count_if(resolved['overdue']),
        count_if(created & (Ticket.first_response_at.is_not(None)) & (Ticket.first_response_at <= Ticket.response_due_at)),
        count_if(created & (Ticket.first_response_at.is_not(None))),
        count_if(created & resolved['on_time']), count_if(created & (resolved['on_time'] | resolved['late'])),
        count_if(created & resolved['untracked']),
    ).group_by(Ticket.organization_id)
    fields = ('total', 'created', 'open', 'response_overdue', 'resolution_overdue',
              'response_on_time', 'response_measured', 'resolution_on_time', 'resolution_measured', 'untracked')
    return {row[0]: dict(zip(fields, row[1:])) for row in rows}


def report_values(report_period, month_value):
    if report_period not in PERIODS:
        abort(400, description='Неизвестный период отчёта.')
    month = period(month_value)
    orgs, _ = selected_organization_scope()
    org_ids = {o.id for o in orgs}
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    start = now - timedelta(days=PERIODS[report_period])
    costs = financial_summary(org_ids, month)
    kkm, registry_ok = kkm_summary(org_ids, report_period)
    devices = device_summary(org_ids, start, now)
    support = support_summary(org_ids, start, now)
    providers = provider_summary(org_ids, start, now)
    site_count = dict(db.session.query(Site.organization_id, func.count()).filter(
        Site.organization_id.in_(org_ids), Site.archived.is_(False)).group_by(Site.organization_id))
    return dict(rows=[dict(name=o.name, id=o.id, site_count=site_count.get(o.id, 0),
                           cost=costs.get(o.id) if costs is not None else None,
                           kkm=kkm.get(o.id) if kkm is not None else None,
                           devices=devices.get(o.id) if devices is not None else None,
                           support=support.get(o.id) if support is not None else None,
                           providers=providers.get(o.id) if providers is not None else None)
                      for o in orgs],
                costs_access=costs is not None, kkm_access=kkm is not None, registry_ok=registry_ok,
                device_access=devices is not None, support_access=support is not None, provider_access=providers is not None,
                report_period=report_period, month=month_value, periods=PERIODS, money=money)
