"""IT management report; only scalar fields and recorded evidence are read.

Costs are not fabricated: organization ledger amounts, current provider tariff
and recorded HelpDesk labour minutes remain distinct measures. A source's
permission never grants access to another source or organization.
"""
import re
import unicodedata
from collections import Counter, defaultdict
from datetime import UTC, date, datetime, time, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace

from flask import Blueprint, abort, request
from sqlalchemy import and_, literal, or_

from models import (
    SITE_LINKS,
    Device,
    DeviceOutage,
    Organization,
    Provider,
    ProviderOutage,
    Site,
    Ticket,
    User,
    db,
)
from templates.availability.routes import can_read as monitor_access
from templates.availability.service import REASONS
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user_permissions
from templates.helpdesk.scope import OPEN, is_staff, staff_for, visible_tickets
from templates.helpdesk.statistics import add_counts, bucket, compliance
from templates.itsm.common import private_template, require
from templates.roles.permissions import Permissions as P
from templates.sites.manager_report import financial_summary, money
from templates.sites.provider_outages import scope_ids as provider_scope

itsm_report_bp = Blueprint('itsm_report', __name__, url_prefix='/itsm/report')
REPORT = 'itsm_report_read'
MOSCOW = timezone(timedelta(hours=3))
MAX_DAYS = 93
PROVIDER_CAUSES = {'provider_confirmed': 'Причина подтверждена провайдером',
                   'unknown': 'Причина не подтверждена'}


def date_field(value):
    if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value):
        abort(400, description='Неверная дата отчёта.')
    try:
        return date.fromisoformat(value)
    except ValueError:
        abort(400, description='Неверная дата отчёта.')


def report_period(start_value, end_value, now):
    today = now.replace(tzinfo=UTC).astimezone(MOSCOW).date()
    end = date_field(end_value) if end_value else today
    try:
        start = date_field(start_value) if start_value else end - timedelta(days=29)
        if start > end or end > today or (end - start).days + 1 > MAX_DAYS:
            raise ValueError
        begin = datetime.combine(start, time.min, tzinfo=MOSCOW).astimezone(UTC).replace(tzinfo=None)
        finish = datetime.combine(end + timedelta(days=1), time.min, tzinfo=MOSCOW).astimezone(UTC).replace(tzinfo=None)
    except (ValueError, OverflowError):
        abort(400, description=f'Период не может превышать {MAX_DAYS} дней и включать будущие даты.')
    return start, end, begin, min(finish, now)


def month_field(value, default):
    value = value or default.strftime('%Y-%m')
    return date_field(value + '-01')


def title_key(value):
    """Exact normalized recorded topic; never render the title or infer a cause."""
    return ' '.join(unicodedata.normalize('NFKC', value).casefold().split())


def ticket_metrics(org_ids, site_ids, start, end, now, *, can_sites, can_devices):
    if not is_staff() or not is_module_enabled('helpdesk'):
        return None
    query = visible_tickets().filter(
        Ticket.organization_id.in_(org_ids), Ticket.created_at < now,
        or_(and_(Ticket.created_at >= start, Ticket.created_at < end), Ticket.status.in_(OPEN)))
    # Optional source data must not be fetched unless that independent source
    # is readable. Join on BOTH id and organization, rejecting corrupt links.
    site_col = literal(None).label('site_id')
    device_col = literal(None).label('device_id')
    if can_sites:
        query = query.outerjoin(Site, and_(Site.id == Ticket.site_id, Site.organization_id == Ticket.organization_id))
        site_col = Site.id.label('site_id')
    if can_devices:
        query = query.outerjoin(Device, and_(Device.id == Ticket.device_id, Device.organization_id == Ticket.organization_id))
        device_col = Device.id.label('device_id')
    # Current authorized technicians only. A transferred/deactivated
    # historical assignee must not expose their live profile in this report.
    eligible = {}
    for org in Organization.query.filter(Organization.id.in_(org_ids)):
        eligible[org.id] = {person.id: (person.full_name or '').strip() or person.username
            for person in staff_for(org).with_entities(User.id, User.username, User.full_name)}
    rows = query.with_entities(
        Ticket.organization_id, site_col, device_col, Ticket.title,
        Ticket.assignee_id,
        Ticket.status, Ticket.priority, Ticket.created_at, Ticket.first_response_at, Ticket.response_due_at,
        Ticket.resolved_at, Ticket.resolution_due_at, Ticket.spent_minutes,
    ).yield_per(500)
    org_counts = {oid: bucket() for oid in org_ids}
    site_counts = {sid: bucket() for sid in site_ids}
    assignees = {}
    repeats = Counter()
    repeat_sites = defaultdict(set)
    for row in rows:
        active = row.status in OPEN
        in_period = start <= row.created_at < end
        count = org_counts[row.organization_id]
        counters = [count]
        if row.site_id in site_counts:
            counters.append(site_counts[row.site_id])
        if row.assignee_id is None:
            staff_key, name = (row.organization_id, None), 'Не назначен'
        elif row.assignee_id in eligible.get(row.organization_id, {}):
            staff_key, name = (row.organization_id, row.assignee_id), eligible[row.organization_id][row.assignee_id]
        else:
            staff_key, name = (row.organization_id, -1), 'Бывший или недоступный исполнитель'
        actor = assignees.setdefault(staff_key, (name, bucket()))[1]
        counters.append(actor)
        # Invalid/future event timestamps are not measured compliance.
        def happened(stamp, created=row.created_at):
            return stamp if stamp is not None and created <= stamp <= now else None

        def deadline(stamp, created=row.created_at):
            return stamp if stamp is not None and stamp >= created else None

        measured = SimpleNamespace(
            status=row.status, created_at=row.created_at, spent_minutes=row.spent_minutes,
            first_response_at=happened(row.first_response_at), response_due_at=deadline(row.response_due_at),
            resolved_at=happened(row.resolved_at), resolution_due_at=deadline(row.resolution_due_at),
        )
        add_counts(counters, measured, active, in_period, now)
        if in_period:
            anchor = ('device', row.device_id) if row.device_id is not None else (
                ('site', row.site_id) if row.site_id is not None else None)
            if anchor:
                key = (row.organization_id, *anchor, title_key(row.title))
                repeats[key] += 1
                repeat_sites[key].add(row.site_id if row.site_id in site_counts else None)
    for key, count in repeats.items():
        if count > 1:
            org_counts[key[0]]['repeat_groups'] += 1
            org_counts[key[0]]['repeat_tickets'] += count - 1
            # A device may move between sites; do not allocate mixed groups.
            owners = repeat_sites[key]
            if len(owners) == 1 and None not in owners:
                sid = next(iter(owners))
                site_counts[sid]['repeat_groups'] += 1
                # Only group count is attributed to the site, not ticket count.
    return {'organizations': org_counts, 'sites': site_counts,
            'assignees': sorted(
                ((oid, name, count) for (oid, _), (name, count) in assignees.items()),
                key=lambda item: (item[0], -item[2]['queue'], -item[2]['created'], item[1].casefold())),
            'repeat_access': can_sites or can_devices}


def downtime(rows, org_ids, start, end, causes, *, device=False):
    totals = {oid: {'episodes': 0, 'seconds': 0, 'causes': Counter(), 'cause_episodes': Counter(),
                    'repeated_sources': 0, 'repeat_episodes': 0, 'stopped': 0} for oid in org_ids}
    per_source = Counter()
    for row in rows:
        duration = (min(row.ended_at or end, end) - max(row.started_at, start)).total_seconds()
        if duration <= 0:
            continue
        result = totals[row.organization_id]
        result['episodes'] += 1
        result['seconds'] += duration
        cause = causes.get(row.cause, 'Причина неизвестна')
        result['causes'][cause] += duration
        result['cause_episodes'][cause] += 1
        per_source[row.organization_id, row.source_id] += 1
        if device and row.stopped and row.ended_at is not None and row.ended_at <= end:
            result['stopped'] += 1
    for (oid, _), count in per_source.items():
        if count > 1:
            totals[oid]['repeated_sources'] += 1
            totals[oid]['repeat_episodes'] += count - 1
    return totals


def device_downtime(org_ids, start, end):
    if not monitor_access():
        return None
    query = db.session.query(
        DeviceOutage.organization_id, DeviceOutage.device_id.label('source_id'),
        DeviceOutage.started_at, DeviceOutage.ended_at, DeviceOutage.reason.label('cause'), DeviceOutage.stopped,
    ).join(Device, and_(Device.id == DeviceOutage.device_id, Device.organization_id == DeviceOutage.organization_id))
    rows = query.filter(DeviceOutage.organization_id.in_(org_ids), DeviceOutage.started_at < end,
                        or_(DeviceOutage.ended_at.is_(None), DeviceOutage.ended_at > start)).yield_per(500)
    return downtime(rows, org_ids, start, end, REASONS, device=True)


def provider_downtime(org_ids, start, end, *, can_sites):
    # The outage journal is reached through the sites blueprint.
    if not can_sites:
        return None
    ids = provider_scope(org_ids)
    if ids is None:
        return None
    rows = db.session.query(
        ProviderOutage.organization_id, ProviderOutage.provider_id.label('source_id'), ProviderOutage.started_at,
        ProviderOutage.ended_at, ProviderOutage.cause, literal(False).label('stopped'),
    ).filter(ProviderOutage.organization_id.in_(ids), ProviderOutage.started_at < end,
             or_(ProviderOutage.ended_at.is_(None), ProviderOutage.ended_at > start)).yield_per(500)
    return downtime(rows, ids, start, end, PROVIDER_CAUSES)


def tariffs(org_ids, *, can_sites):
    """Current monthly quoted tariffs, NOT actual historic site expenditures."""
    if not can_sites:
        return None
    ids = provider_scope(org_ids)
    if ids is None:
        return None
    links = SITE_LINKS['providers']
    grouped = defaultdict(list)
    # Unique active same-org links are required; shared or ambiguous tariffs
    # cannot be apportioned reliably across sites.
    rows = db.session.query(Provider.id, Provider.organization_id, Provider.price, Site.id.label('site_id')).join(
        links, links.c.resource_id == Provider.id).join(
        Site, and_(Site.id == links.c.site_id, Site.organization_id == Provider.organization_id)).filter(
        Provider.organization_id.in_(ids), Provider.status == 'Активен', Site.archived.is_(False))
    for provider_id, org_id, price, sid in rows:
        grouped[org_id, provider_id].append((sid, price))
    result = {}
    for entries in grouped.values():
        for sid, price in entries:
            values = result.setdefault(sid, {'known': 0, 'unknown': 0, 'ambiguous': 0, 'amount': Decimal(0)})
            if len(entries) != 1:
                values['ambiguous'] += 1
            elif price is None or price < 0:
                values['unknown'] += 1
            else:
                values['known'] += 1
                values['amount'] += price
    return result


@itsm_report_bp.get('/')
def index():
    require(REPORT)
    now = datetime.now(UTC).replace(tzinfo=None)
    start_date, end_date, start, end = report_period(request.args.get('start'), request.args.get('end'), now)
    month = month_field(request.args.get('month'), end_date)
    orgs, _ = selected_organization_scope()
    org_ids = {org.id for org in orgs}
    permissions = set(get_current_user_permissions())
    can_sites = P.sites_read in permissions and is_module_enabled('sites')
    can_devices = P.devices_read in permissions and is_module_enabled('devices')
    sites = (db.session.query(Site.id, Site.organization_id, Site.name, Site.archived).filter(
        Site.organization_id.in_(org_ids)).order_by(Site.name, Site.id).all()) if can_sites else []
    tickets = ticket_metrics(org_ids, {site.id for site in sites}, start, end, now,
                             can_sites=can_sites, can_devices=can_devices)
    cost = financial_summary(org_ids, month)
    devices = device_downtime(org_ids, start, end)
    providers = provider_downtime(org_ids, start, end, can_sites=can_sites)
    site_tariffs = tariffs(org_ids, can_sites=can_sites)
    return private_template('itsm/report.html', organizations=orgs, sites=sites, tickets=tickets,
                            costs=cost, device_outages=devices, provider_outages=providers,
                            tariffs=site_tariffs, can_sites=can_sites, start_date=start_date.isoformat(),
                            end_date=end_date.isoformat(), month=month.strftime('%Y-%m'), money=money,
                            compliance=compliance, minute=lambda seconds: f'{seconds / 60:.1f}',
                            tariff_money=lambda amount: money(int(amount * 100)))
