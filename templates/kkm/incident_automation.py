"""Opt-in confirmed KKM response-loss -> HelpDesk, isolated by passport ownership."""
import re
from datetime import timedelta
from hashlib import sha256
from hmac import compare_digest

from flask import (
    abort,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)
from sqlalchemy import func, or_, select

from models import (
    SITE_LINKS,
    AuditEvent,
    KKMAllowedDestination,
    KKMIncident,
    KKMIncidentWatch,
    KKMRegistryObject,
    KKMRegistryState,
    Site,
    Ticket,
    User,
    db,
)
from templates.auth.admin_scope import admin_csrf
from templates.auth.session_security import browser_csrf_token
from templates.availability.incident_tickets import (
    add_observation,
    create_ticket,
    duration_text,
)
from templates.availability.service import utcnow
from templates.base.module_registry import is_module_enabled
from templates.changes.service import active_deferral, defer_ticket, deferrals_for, matching_deferral, observe_planned, release
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.helpdesk.scope import visible_tickets
from templates.roles.database_roles import read_roles_for_user
from templates.roles.permissions import Permissions as P
from templates.roles.permissions import Role

from .kkm_config import _decrypted
from .kkm_networks import DestinationDenied, connection_url

MANAGE = {P.kkm_manage, P.sites_read, P.sites_manage, P.helpdesk_manage, P.organizations_manage_all}
# Never infer a continuous outage from a single transient probe or a long gap.
MIN_CONFIRM = timedelta(seconds=60)
MAX_CONFIRM = timedelta(minutes=30)
MAX_OBSERVATION = timedelta(minutes=3)


def can_manage():
    return MANAGE.issubset(get_current_user_permissions())


def _digest(row):
    # Randomized authenticated ciphertext, not a password hash or a plaintext digest.
    return sha256(row.encrypted_data.encode()).hexdigest()


def _lock_registry():
    # Same lock order as registry edits and confirmed site matching.
    return db.session.execute(select(KKMRegistryState.initialized).where(
        KKMRegistryState.id == 1).with_for_update()).scalar_one_or_none() is True


def _unique_link(object_id, *, lock=False):
    """Even an archived second link makes the association ambiguous."""
    links = SITE_LINKS['kkm']
    ids = db.session.execute(select(links.c.site_id).where(
        links.c.resource_id == object_id).limit(2)).scalars().all()
    if len(ids) != 1:
        return None
    query = Site.query.filter_by(id=ids[0], archived=False)
    return (query.with_for_update() if lock else query).first()


def _actor_authorized(watch):
    actor = db.session.get(User, watch.actor_id)
    return bool(actor and actor.is_active
                and MANAGE.issubset(Role.get_effective_permissions(read_roles_for_user(actor.id, db=db.session))))


def _open_incident(object_id):
    return KKMIncident.query.filter_by(object_id=object_id, ended_at=None).with_for_update().first()


def _finish(watch, now, *, stopped):
    row = _open_incident(watch.object_id)
    if row and row.organization_id == watch.organization_id and row.site_id == watch.site_id:
        row.ended_at = max(row.confirmed_at, now)
        row.stopped = stopped
        release(matching_deferral('kkm', row, watch.object_id), now, 'closed')
        add_observation(row.ticket_id, row.organization_id, now, 'kkm_monitoring',
                        'Контроль ККМ прекращён; восстановление не подтверждено' if stopped
                        else 'ККМ: получен корректный ответ API; статус заявки не изменён')


def _valid_site(watch, site):
    return bool(site and site.id == watch.site_id and site.organization_id == watch.organization_id)


def _allowed(obj):
    try:
        # Read current policy with this transaction; never contact equipment.
        rules = db.session.execute(select(KKMAllowedDestination.__table__)).all()
        connection_url(obj, rules=rules)
    except DestinationDenied:
        return False
    return True


def _label(obj):
    from .kkm_service import safe_value
    return str(safe_value(obj, f"{obj['city']} · {obj['name']}"))[:200]


def _automatic_ticket(watch, site, incident, now):
    if incident.ticket_id or not is_module_enabled('helpdesk'):
        return
    if defer_ticket('kkm', incident, watch.object_id, now, site_id=watch.site_id, revision=watch.revision):
        return
    ticket = create_ticket(site.organization_id, site, f'ККМ: нет ответа · {incident.object_name}',
                           'Два независимых опроса ККМ с интервалом не менее минуты не получили '
                           'сетевого ответа. Это недоступность API из сети мониторинга, '
                           'а не установленная причина сбоя кассы или провайдера.',
                           now, 'kkm_monitoring')
    if ticket:
        incident.ticket_id = ticket.id
        release(matching_deferral('kkm', incident, watch.object_id), now, 'ticket')


def record_observation(obj, state, began, finished):
    """Only invoked after the original (non-cached) poll, in its own app context.

    The registry lock serializes configuration, explicit links and independent
    worker observations. Start/finish timestamps reject concurrent duplicate
    polls and stale in-flight observations created before enrollment.
    """
    oid = obj['id']
    if (state not in ('up', 'down', 'unknown', 'blocked') or finished < began
            or finished - began > MAX_OBSERVATION):
        return
    if not db.session.get(KKMIncidentWatch, oid):
        return
    if not _lock_registry():
        return
    watch = KKMIncidentWatch.query.filter_by(object_id=oid).populate_existing().with_for_update().first()
    if not watch or began < watch.configured_at or (watch.last_finished and began <= watch.last_finished):
        return
    row = db.session.get(KKMRegistryObject, oid)
    site = _unique_link(oid, lock=True)
    if (not row or not compare_digest(watch.revision, _digest(row)) or not _valid_site(watch, site)
            or not _actor_authorized(watch) or not is_module_enabled('sites') or not is_module_enabled('kkm')):
        # Binding changed or authority revoked; never move an open incident to
        # another organization and never report a fake recovery.
        _finish(watch, finished, stopped=True)
        db.session.delete(watch)
        db.session.commit()
        return
    current = _decrypted(row)
    if current != obj:
        # A poll from a previous configuration, e.g. finished after import.
        return
    if state == 'blocked':
        # A preflight denial was not a measurement. It only clears pending evidence.
        watch.suspect_at = None
        db.session.commit()
        return
    if not _allowed(current):
        state = 'unknown'
    watch.last_finished = finished
    if state == 'unknown':
        watch.suspect_at = None
    elif state == 'up':
        watch.suspect_at = None
        _finish(watch, finished, stopped=False)
    else:
        incident = _open_incident(oid)
        if incident:
            # A fresh non-cached down observation is required after the window;
            # never create a new ticket just because KKM polling stopped.
            deferred = matching_deferral('kkm', incident, watch.object_id)
            if (deferred and deferred.auto_deferred and deferred.released_at is None and incident.organization_id == site.organization_id
                    and incident.site_id == site.id and not active_deferral(
                        deferred, finished, site_id=watch.site_id, revision=watch.revision)):
                _automatic_ticket(watch, site, incident, finished)
        elif watch.suspect_at is None or finished - watch.suspect_at > MAX_CONFIRM:
            watch.suspect_at = finished
        elif began - watch.suspect_at >= MIN_CONFIRM:
            label = _label(current)
            incident = KKMIncident(object_id=oid, object_name=label, site_id=site.id,
                                   organization_id=site.organization_id, started_at=watch.suspect_at,
                                   confirmed_at=finished)
            db.session.add(incident)
            observe_planned('kkm', incident, watch.object_id, finished, site_id=watch.site_id, revision=watch.revision)
            _automatic_ticket(watch, site, incident, finished)
            watch.suspect_at = None
    db.session.commit()


def _ids():
    if P.sites_read not in get_current_user_permissions() or not is_module_enabled('sites'):
        abort(403)
    return [org.id for org in selected_organization_scope()[0]]


def _audit(watch, action):
    user = get_current_user()
    db.session.add(AuditEvent(organization_id=watch.organization_id, actor_id=user.id,
                              actor=user.username, resource='kkm_incident_watch', record_id=watch.site_id, action=action))


def configure():
    ids = _ids()
    if not can_manage():
        abort(403)
    admin_csrf()
    oid = request.form.get('object_id', '')
    op = request.form.get('action')
    if not re.fullmatch(r'[\w.-]{1,128}', oid) or op not in ('enable', 'disable'):
        abort(400)
    if not _lock_registry():
        abort(409)
    watch = KKMIncidentWatch.query.filter_by(object_id=oid).with_for_update().first()
    # Existing historical binding must be stopped in the original organization.
    if watch and watch.organization_id not in ids:
        abort(404)
    now = utcnow()
    if op == 'disable':
        if not watch:
            abort(404)
        _finish(watch, now, stopped=True)
        _audit(watch, 'disable')
        db.session.delete(watch)
    else:
        if not is_module_enabled('helpdesk'):
            abort(409)
        row = db.session.get(KKMRegistryObject, oid)
        site = _unique_link(oid, lock=True)
        if not row or not site or site.organization_id not in ids:
            abort(409, description='Требуется единственная активная привязка ККМ к паспорту объекта.')
        if not _allowed(_decrypted(row)):
            abort(409, description='Сначала разрешите соответствующий адрес ККМ.')
        revision = _digest(row)
        if watch and watch.site_id == site.id and compare_digest(watch.revision, revision):
            # Repeat form submit is a no-op, not a reset of confirmation evidence.
            return redirect(url_for('kkm.incidents'), 303)
        if watch:
            _finish(watch, now, stopped=True)
        elif _open_incident(oid):
            # Orphaned historical link must not be re-used across organizations.
            abort(409, description='Есть незавершённое историческое наблюдение. Требуется проверка привязки.')
        else:
            watch = KKMIncidentWatch(object_id=oid)
            db.session.add(watch)
        watch.organization_id = site.organization_id
        watch.site_id = site.id
        watch.revision = revision
        watch.actor_id = get_current_user().id
        watch.configured_at = now
        watch.last_finished = watch.suspect_at = None
        _audit(watch, 'enable')
    db.session.commit()
    flash('Настройки автоматических заявок ККМ сохранены.', 'success')
    return redirect(url_for('kkm.incidents'), 303)


def journal():
    ids = _ids()
    days = request.args.get('days', 30, type=int)
    if days not in (7, 30, 90):
        abort(400)
    now = utcnow()
    cutoff = now - timedelta(days=days)
    watch_page = KKMIncidentWatch.query.filter(KKMIncidentWatch.organization_id.in_(ids)).order_by(
        KKMIncidentWatch.object_id).paginate(page=max(1, request.args.get('wpage', 1, type=int)),
                                           per_page=30, error_out=False)
    # Candidates are registry objects attached to selected organization passports.
    # Foreign and archived duplicates are rejected on save globally.
    links = SITE_LINKS['kkm']
    candidates = []
    if can_manage():
        query = db.session.query(KKMRegistryObject, Site).join(
            links, links.c.resource_id == KKMRegistryObject.object_id).join(
            Site, Site.id == links.c.site_id).filter(Site.organization_id.in_(ids), Site.archived.is_(False),
            ~select(KKMIncidentWatch.object_id).where(
                KKMIncidentWatch.object_id == KKMRegistryObject.object_id).exists())
        candidate_page = query.order_by(Site.name, KKMRegistryObject.object_id, Site.id).paginate(
            page=max(1, request.args.get('cpage', 1, type=int)), per_page=30, error_out=False)
        candidates = [(row.object_id, _label(_decrypted(row)), site.name)
                      for row, site in candidate_page.items if _valid_candidate(row.object_id, site)]
    else:
        candidate_page = None
    watched = []
    for watch in watch_page.items:
        row = db.session.get(KKMRegistryObject, watch.object_id)
        site = _unique_link(watch.object_id)
        same = bool(row and compare_digest(watch.revision, _digest(row)) and _valid_site(watch, site))
        label = _label(_decrypted(row)) if same else 'Привязка или настройки изменились'
        watched.append((watch, label, same and _actor_authorized(watch) and _allowed(_decrypted(row))))
    query = KKMIncident.query.filter(KKMIncident.organization_id.in_(ids),
                                     or_(KKMIncident.ended_at.is_(None), KKMIncident.ended_at >= cutoff))
    page = query.order_by(KKMIncident.ended_at.is_not(None), KKMIncident.started_at.desc(), KKMIncident.id.desc()).paginate(
        page=max(1, request.args.get('page', 1, type=int)), per_page=30, error_out=False)
    ticket_ids = [record.ticket_id for record in page.items if record.ticket_id]
    tickets = {t.id: t for t in visible_tickets().filter(Ticket.id.in_(ticket_ids)).all()} if ticket_ids else {}
    repetitions = {(oid, org): count for oid, org, count in query.with_entities(
        KKMIncident.object_id, KKMIncident.organization_id, func.count()).filter(
        KKMIncident.object_id.in_([r.object_id for r in page.items])).group_by(
        KKMIncident.object_id, KKMIncident.organization_id)}
    response = make_response(render_template('kkm/incidents.html', days=days, now=now, page=page,
        watched=watched, watch_page=watch_page, candidates=candidates, candidate_page=candidate_page,
        manage=can_manage(), csrf=browser_csrf_token(), tickets=tickets, repetitions=repetitions,
        duration=duration_text, maintenance=deferrals_for('kkm', page.items, now)))
    response.cache_control.no_store = True
    return response


def _valid_candidate(object_id, site):
    match = _unique_link(object_id)
    return bool(match and match.id == site.id)
