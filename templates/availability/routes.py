import hashlib
import hmac
import re
import secrets
from datetime import timedelta
from urllib.parse import urlsplit

from flask import (
    Blueprint,
    abort,
    current_app,
    flash,
    redirect,
    render_template,
    request,
    send_file,
    send_from_directory,
    session,
    url_for,
)
from sqlalchemy import and_, case, func, or_
from sqlalchemy.orm import joinedload

from models import Device, DeviceMonitor, DeviceOutage, DeviceProfile, Ticket, db
from templates.auth.session_security import browser_csrf_token
from templates.availability.profiles import (
    MAX_AGE,
    PROFILE_FILTERS,
    PROFILE_JOIN,
    capacity,
    profile_context,
    save_profile,
    validate_report,
)
from templates.availability.service import (
    REASONS,
    SAME_DEVICE,
    STATES,
    check_escalations,
    check_timeouts,
    enabled,
    finish_outage,
    history,
    receive,
    report_outage,
    utcnow,
)
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.changes.service import deferrals_for
from templates.devices.devices import search_devices
from templates.helpdesk.scope import OPEN, STATUSES, is_staff, visible_tickets
from templates.helpdesk.sla import resolution_state
from templates.roles.permissions import Permissions as P

availability_bp = Blueprint('availability', __name__, url_prefix='/monitoring/devices')


def can_read():
    return {P.devices_read, P.monitoring_read}.issubset(get_current_user_permissions()) and enabled()


def can_manage():
    return {P.devices_manage, P.monitoring_manage}.issubset(get_current_user_permissions())


def devices():
    orgs, _ = selected_organization_scope()
    return Device.query.filter(Device.organization_id.in_([org.id for org in orgs]))


def down_count(org_ids):
    if not org_ids or not can_read():
        return 0
    return DeviceMonitor.query.join(Device, SAME_DEVICE).filter(
        Device.organization_id.in_(org_ids), DeviceMonitor.state == 'down').count()


def site_states(site, rows):
    if site.archived or not rows or not can_read():
        return {}
    return {did: STATES[state] for did, state in db.session.query(
        DeviceMonitor.device_id, DeviceMonitor.state).filter(
            DeviceMonitor.organization_id == site.organization_id,
            DeviceMonitor.device_id.in_([r.id for r in rows]))}


@availability_bp.app_context_processor
def links():
    if request.blueprint not in ('devices', 'inventory', 'sites') or not can_read():
        return {}
    return {'availability_access': True}


@availability_bp.before_request
def check_access():
    if request.endpoint == 'availability.signal':
        if not enabled():
            abort(404)
    elif not can_read():
        abort(403)


def configured_agent_origin():
    """Only operator-configured HTTPS origins safe to display in shell examples."""
    value = current_app.config.get('PUBLIC_ORIGIN')
    if not isinstance(value, str) or not re.fullmatch(
            r'https://(?:[a-z0-9][a-z0-9.-]*|\[[0-9a-f:]+\])(?::[0-9]{1,5})?/?',
            value, re.IGNORECASE | re.ASCII):
        return None
    try:
        url = urlsplit(value)
        host = url.hostname.rstrip('.')
        port = url.port
        if not host or port == 0:
            return None
    except (AttributeError, ValueError):
        return None
    if ':' in host:
        host = f'[{host}]'
    return 'https://' + host + (f':{port}' if port not in (None, 443) else '')


@availability_bp.context_processor
def labels():
    return dict(states=STATES, reasons=REASONS, manage=can_manage(),
                agent_origin=configured_agent_origin(),
                can_automate=is_staff() and is_module_enabled('helpdesk'),
                moscow=lambda t: (t + timedelta(hours=3)).strftime('%d.%m.%Y %H:%M') if t else '—')


def filtered_devices():
    term = request.args.get('q', '').strip()[:100]
    view = request.args.get('view', 'all')
    report = request.args.get('report', '')
    if report not in PROFILE_FILTERS:
        abort(400)
    query = devices().outerjoin(DeviceMonitor, SAME_DEVICE).outerjoin(DeviceProfile, PROFILE_JOIN)
    if term:
        query = search_devices(query, term, extra_columns=[
            DeviceProfile.data[key].as_string() for key in ('hostname', 'os', 'cpu')])
    cutoff = utcnow() - MAX_AGE
    if report == 'low':
        query = query.filter(DeviceProfile.low_space.is_(True))
    elif report == 'stale':
        query = query.filter(DeviceProfile.received_at < cutoff)
    elif report == 'missing':
        query = query.filter(DeviceProfile.device_id.is_(None))
    elif report == 'present':
        query = query.filter(DeviceProfile.device_id.isnot(None))
    if view not in ('all', 'off', *STATES):
        abort(400)
    return query, view, report, term, cutoff


def by_state(query, view):
    if view == 'all':
        return query
    return query.filter(DeviceMonitor.state == (None if view == 'off' else view))


@availability_bp.get('/')
def index():
    query, view, report, term, cutoff = filtered_devices()
    counts = dict(query.with_entities(DeviceMonitor.state, func.count(Device.id)).group_by(DeviceMonitor.state).all())
    filters = {'all': ('Все', sum(counts.values())), **{k: (v, counts.get(k, 0)) for k, v in STATES.items()},
               'off': ('Без контроля', counts.get(None, 0))}
    page = by_state(query, view).options(joinedload(Device.organization)).order_by(
        case({'down': 0, 'waiting': 1, 'up': 2}, value=DeviceMonitor.state, else_=3),
        Device.name, Device.id,
    ).paginate(page=max(1, request.args.get('page', 1, type=int)), per_page=30, error_out=False)
    ids = [d.id for d in page.items]
    monitors, profiles = {}, {}
    rows = query.filter(Device.id.in_(ids)).with_entities(
        Device.id, DeviceMonitor.state, DeviceMonitor.timeout_minutes, DeviceMonitor.last_signal,
        DeviceProfile.received_at, DeviceProfile.low_space,
        DeviceProfile.data['hostname'].as_string().label('hostname'),
        DeviceProfile.data['os'].as_string().label('os'),
        DeviceProfile.data['ram'].as_string().label('ram'),
    )
    for row in rows:
        if row.state:
            monitors[row.id] = row
        if row.received_at:
            profiles[row.id] = row
    scoped_orgs = {d.id: d.organization_id for d in page.items}
    outages = [outage for outage in DeviceOutage.query.filter(
        DeviceOutage.device_id.in_(ids), DeviceOutage.ended_at.is_(None)
    ).all() if outage.organization_id == scoped_orgs[outage.device_id]]
    badges = deferrals_for('device', outages)
    maintenance = {outage.device_id: badges[outage.id] for outage in outages if outage.id in badges}
    return render_template('availability/index.html', page=page, monitors=monitors, filters=filters,
                           maintenance=maintenance,
                           view=view, term=term, profiles=profiles, cutoff=cutoff, capacity=capacity,
                           report=report, report_filters=PROFILE_FILTERS)


@availability_bp.get('/incidents')
def incidents():
    """Current and recent outages, without exposing devices or tickets outside scope."""
    days = request.args.get('days', 30, type=int)
    view = request.args.get('view', 'all')
    term = request.args.get('q', '').strip()[:100]
    if days not in (7, 30, 90) or view not in ('all', 'active', 'recovered', 'stopped'):
        abort(400)
    now = utcnow()
    orgs, _ = selected_organization_scope()
    query = db.session.query(DeviceOutage, Device).join(Device, and_(
        DeviceOutage.device_id == Device.id, DeviceOutage.organization_id == Device.organization_id,
    )).filter(Device.organization_id.in_([org.id for org in orgs]), or_(
        DeviceOutage.ended_at.is_(None), DeviceOutage.ended_at >= now - timedelta(days=days),
    ))
    if term:
        query = search_devices(query, term)
    statuses = {
        'active': DeviceOutage.ended_at.is_(None),
        'recovered': and_(DeviceOutage.ended_at.isnot(None), DeviceOutage.stopped.is_(False)),
        'stopped': and_(DeviceOutage.ended_at.isnot(None), DeviceOutage.stopped.is_(True)),
    }
    counts = dict(query.with_entities(
        case((statuses['active'], 'active'), (statuses['stopped'], 'stopped'),
             else_='recovered').label('state'), func.count(DeviceOutage.id),
    ).group_by('state').all())
    if view != 'all':
        query = query.filter(statuses[view])
    page_number = max(1, request.args.get('page', 1, type=int))
    total = sum(counts.values()) if view == 'all' else counts.get(view, 0)
    pages = max(1, (total + 29) // 30)
    page_number = min(pages, page_number)
    rows = query.options(joinedload(Device.organization)).order_by(
        case((DeviceOutage.ended_at.is_(None), 0), else_=1),
        DeviceOutage.started_at.desc(), DeviceOutage.id.desc(),
    ).offset((page_number - 1) * 30).limit(30).all()
    ids = {outage.ticket_id for outage, _ in rows if outage.ticket_id}
    tickets = {t.id: t for t in visible_tickets().filter(Ticket.id.in_(ids)).options(joinedload(Ticket.assignee)).all()} if ids else {}

    repetitions = {(device_id, organization_id): count for device_id, organization_id, count in
        db.session.query(DeviceOutage.device_id, DeviceOutage.organization_id, func.count()).filter(
            DeviceOutage.organization_id.in_([org.id for org in orgs]), DeviceOutage.device_id.in_([d.id for _, d in rows]),
            or_(DeviceOutage.ended_at.is_(None), DeviceOutage.ended_at >= now - timedelta(days=days)),
        ).group_by(DeviceOutage.device_id, DeviceOutage.organization_id)}
    from templates.availability.incident_tickets import duration_text

    def duration(outage):
        return duration_text(outage.started_at, outage.ended_at or now)

    perms = set(get_current_user_permissions())
    kkm_access = (bool({P.kkm_read, P.kkm_manage}.intersection(perms))
                  and {P.organizations_manage_all, P.sites_read}.issubset(perms)
                  and is_module_enabled('kkm') and is_module_enabled('sites') and 'kkm' in current_app.blueprints)
    provider_access = ({P.providers_read, P.sites_read}.issubset(perms) and is_module_enabled('providers')
                       and is_module_enabled('sites') and 'sites' in current_app.blueprints)

    return render_template('availability/incidents.html', rows=rows, counts=counts, view=view,
                           term=term, days=days, page_number=page_number, pages=pages,
                           tickets=tickets, duration=duration, statuses=STATUSES, active_statuses=OPEN,
                           resolution_state=resolution_state, now=now, csrf=browser_csrf_token(),
                           repetitions=repetitions, kkm_access=kkm_access, provider_access=provider_access,
                           maintenance=deferrals_for('device', [outage for outage, _ in rows], now))


@availability_bp.post('/incidents/<int:outage_id>/ticket')
def incident_ticket(outage_id):
    """For a monitored outage without automatic ticketing, create one on demand."""
    if not is_staff() or not is_module_enabled('helpdesk'):
        abort(403)
    token = request.form.get('csrf_token', '')
    if not token or not token.isascii() or not hmac.compare_digest(token, session.get('browser_csrf_token', '')):
        abort(400)
    # Scope is taken from the authenticated user's active organization, never
    # from form fields. Lock the outage before reading its link/status.
    candidate = DeviceOutage.query.join(Device, and_(
        DeviceOutage.device_id == Device.id, DeviceOutage.organization_id == Device.organization_id,
    )).filter(DeviceOutage.id == outage_id,
             Device.id.in_(devices().with_entities(Device.id).statement)).first_or_404()
    # Device first, outage second: match the signal/watchdog lock order and
    # avoid a deadlock between FK key-share on a new ticket and recovery.
    device = devices().filter_by(id=candidate.device_id).with_for_update().first_or_404()
    outage = history(device).filter_by(id=outage_id).populate_existing().with_for_update().first_or_404()
    ticket = report_outage(device, outage, utcnow(), actor_id=get_current_user().id)
    if ticket is None:
        abort(409)
    db.session.commit()
    return redirect(url_for('helpdesk.detail', ticket_id=ticket.id))


@availability_bp.get('/report.xlsx')
def export():
    from templates.availability.report import workbook
    query, view, _, _, _ = filtered_devices()
    rows = by_state(query, view).options(joinedload(Device.organization)).add_columns(
        DeviceMonitor.state, DeviceProfile.data, DeviceProfile.received_at,
    ).order_by(Device.name, Device.id).yield_per(100)
    return send_file(workbook(rows), download_name='device-profiles.xlsx', as_attachment=True,
                     mimetype='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet')


@availability_bp.get('/device_signal.py')
def agent():
    if not can_manage():
        abort(403)
    return send_from_directory(current_app.root_path, 'scripts/device_signal.py',
                               as_attachment=True, mimetype='text/plain')


@availability_bp.get('/<int:device_id>')
def detail(device_id):
    device = devices().filter_by(id=device_id).first_or_404()
    monitor = DeviceMonitor.query.filter_by(device_id=device.id, organization_id=device.organization_id).first()
    outages = history(device).order_by(DeviceOutage.id.desc()).limit(30).all()
    ids = [row.ticket_id for row in outages if row.ticket_id]
    tickets = {t.id for t in visible_tickets().filter(Ticket.id.in_(ids)).with_entities(Ticket.id)} if ids else set()
    return render_template('availability/detail.html', device=device, monitor=monitor, outages=outages,
                           tickets=tickets, csrf=browser_csrf_token(), maintenance=deferrals_for('device', outages),
                           **profile_context(device, utcnow()))


def digest(token):
    return hashlib.sha256(token.encode('ascii')).hexdigest()


@availability_bp.post('/<int:device_id>')
def configure(device_id):
    if not can_manage():
        abort(403)
    token = request.form.get('csrf_token', '')
    if not token or not token.isascii() or not hmac.compare_digest(token, session.get('browser_csrf_token', '')):
        abort(400)
    device = devices().filter_by(id=device_id).with_for_update().first_or_404()
    monitor = DeviceMonitor.query.filter_by(device_id=device.id).with_for_update().first()
    if monitor and monitor.organization_id != device.organization_id:
        abort(409)
    action = request.form.get('action')
    if action not in ('create', 'update', 'rotate', 'stop'):
        abort(400)
    if (action == 'create') != (monitor is None):
        abort(409)
    now = utcnow()
    if action == 'stop':
        if monitor.state == 'down':
            finish_outage(device, now, stopped=True)
        db.session.delete(monitor)
    if action in ('create', 'update'):
        minutes = request.form.get('minutes', type=int)
        if minutes is None or not 0 <= minutes <= 1440:
            abort(400)
        if monitor is None:
            monitor = DeviceMonitor(device_id=device.id, organization_id=device.organization_id)
        if is_staff() and is_module_enabled('helpdesk'):
            monitor.auto_ticket = request.form.get('auto_ticket') == '1'
        elif 'auto_ticket' in request.form:
            abort(403)
        if monitor.timeout_minutes != minutes:
            monitor.timeout_minutes = minutes
            # A newly enrolled source has not yet sent a real observation.
            # Do not open a false outage while its agent is still being set up.
            monitor.deadline = (now + timedelta(minutes=minutes)
                                if minutes and monitor.state == 'up' and monitor.last_signal else None)
    if action in ('create', 'rotate'):
        secret = secrets.token_urlsafe(32)
        monitor.token_hash = digest(secret)
        db.session.add(monitor)
        db.session.commit()
        return render_template('availability/token.html', device=device, secret=secret)
    db.session.commit()
    flash('Мониторинг отключён.' if action == 'stop' else 'Настройки сохранены.', 'success')
    return redirect(url_for('availability.detail', device_id=device_id))


@availability_bp.post('/signal')
def signal():
    match = re.fullmatch(r'Bearer ([A-Za-z0-9_-]{43})', request.headers.get('Authorization', ''))
    if not match:
        abort(401)
    if request.content_length is None or request.content_length > 65536:
        abort(413)
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict) or data.keys() not in ({'state'}, {'state', 'inventory'}):
            abort(400)
        if data['state'] not in ('up', 'down') or ('inventory' in data and data['state'] != 'up'):
            abort(400)
        profile = validate_report(data['inventory']) if 'inventory' in data else None
    except (ValueError, RecursionError):
        abort(400)
    row = db.session.query(DeviceMonitor, Device).join(Device, SAME_DEVICE).filter(
        DeviceMonitor.token_hash == digest(match[1])).with_for_update().first()
    if not row:
        abort(401)
    monitor, device = row
    now = utcnow()
    if profile:
        save_profile(device, profile, now)
    receive(monitor, device, data['state'], now)
    db.session.commit()
    return '', 204


@availability_bp.cli.command('check')
def check():
    print(f'Новых аварий: {check_timeouts()} · Эскалаций SLA: {check_escalations()}')
