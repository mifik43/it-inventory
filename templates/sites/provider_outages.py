"""Authenticated, manually observed circuit outages; no probe or inferred ISP cause."""
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from flask import abort, request, render_template, make_response, redirect, url_for, flash
from sqlalchemy import func, or_
from sqlalchemy.exc import IntegrityError

from models import (AuditEvent, Provider, ProviderOutage, ProviderOutageAutomation,
                    ProviderOutageTicket, Ticket, User, db)
from templates.auth.admin_scope import admin_csrf
from templates.auth.session_security import browser_csrf_token
from templates.availability.incident_tickets import create_ticket, add_observation, unique_site, duration_text
from templates.base.module_registry import is_module_enabled
from templates.changes.models import ChangeDeferral
from templates.changes.service import active_deferral, defer_ticket, deferrals_for, due_deferrals, matching_deferral, observe_planned, release
from templates.helpdesk.scope import is_staff, staff_for, visible_tickets
from templates.roles.database_roles import read_roles_for_user
from templates.roles.permissions import Role
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.providers.providers import _visible_providers_query, is_provider_superadmin, provider_organization_ids
from templates.roles.permissions import Permissions as P
from templates.sites.resources import available


def can_manage():
    return available('providers') and P.providers_manage in get_current_user_permissions()


def scope_ids(org_ids=None):
    if not available('providers'):
        return None
    if org_ids is None:
        org_ids = {o.id for o in selected_organization_scope()[0]}
    if not is_provider_superadmin():
        org_ids = set(org_ids).intersection(provider_organization_ids())
    return org_ids


def visible_outages():
    ids = scope_ids()
    if ids is None:
        abort(403)
    return ProviderOutage.query.filter(ProviderOutage.organization_id.in_(ids))


def now_utc():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def stamp(name):
    value = request.form.get(name, '')
    try:
        dt = datetime.strptime(value, '%Y-%m-%dT%H:%M')
        if dt > now_utc():
            raise ValueError
        return dt
    except ValueError:
        abort(400, description='Укажите действительное время UTC, не в будущем.')


def cause():
    value = request.form.get('cause', 'unknown')
    if value not in ('unknown', 'provider_confirmed'):
        abort(400)
    if value == 'provider_confirmed' and request.form.get('evidence') != 'yes':
        abort(400, description='Подтвердите наличие свидетельства от провайдера.')
    return value


def audit(row, action):
    user = get_current_user()
    db.session.add(AuditEvent(organization_id=row.organization_id, actor_id=user.id,
                              actor=user.username, resource='provider_outage', record_id=row.id, action=action))


def can_automate():
    return can_manage() and is_staff() and is_module_enabled('helpdesk')


def _authorized(rule, provider):
    if not rule or rule.organization_id != provider.organization_id or not is_module_enabled('helpdesk'):
        return False
    if not provider.organization:
        return False
    actor = staff_for(provider.organization).filter(User.id == rule.actor_id).first()
    rights = Role.get_effective_permissions(read_roles_for_user(actor.id, db=db.session)) if actor else set()
    return ({P.providers_read, P.providers_manage, P.sites_read, P.helpdesk_manage}.issubset(rights)
            and (is_provider_superadmin(actor) or provider.organization_id in provider_organization_ids(actor)))


def _automatic_ticket(provider, row, now=None):
    """Provider is locked before the episode; never infer cause from probe results."""
    if row.cause != 'provider_confirmed' or row.ended_at is not None or provider.organization_id != row.organization_id:
        return
    if db.session.get(ProviderOutageTicket, row.id):
        return
    rule = db.session.get(ProviderOutageAutomation, provider.id)
    if not _authorized(rule, provider):
        return
    now = now or now_utc()
    if defer_ticket('provider', row, provider.id, now):
        return
    site = unique_site('providers', provider.id, provider.organization_id)
    ticket = create_ticket(provider.organization_id, site, f'Интернет-канал: простой · {row.provider_name}',
                           'Недоступность канала зарегистрирована ответственным сотрудником. '
                           'Причина подтверждена провайдером согласно отметке о наличии свидетельства. '
                           'Это не автоматическое заключение по ККМ или другим устройствам.',
                           now, 'provider_monitoring')
    if ticket:
        db.session.add(ProviderOutageTicket(outage_id=row.id, ticket_id=ticket.id))
        release(matching_deferral('provider', row, provider.id), now, 'ticket')


def resume_deferred_providers(now):
    """A confirmed open outage remains actionable after the original window."""
    if not is_module_enabled('helpdesk') or not is_module_enabled('sites') or not is_module_enabled('providers'):
        return
    candidates = [(r.source_id, r.organization_id, r.resource_id)
                  for r in due_deferrals('provider', now)]
    for outage_id, org_id, resource_id in candidates:
        provider = Provider.query.filter_by(id=int(resource_id), organization_id=org_id).with_for_update().first()
        row = (ProviderOutage.query.filter_by(id=outage_id, organization_id=org_id, provider_id=provider.id)
               .populate_existing().with_for_update().first() if provider else None)
        deferred = ChangeDeferral.query.filter_by(source_kind='provider', source_id=outage_id).populate_existing().with_for_update().first()
        if deferred and deferred.released_at is None and not active_deferral(deferred, now):
            if not row or deferred.observed_at != row.started_at or row.ended_at is not None or row.cause != 'provider_confirmed':
                release(deferred, now, 'closed')
            elif db.session.get(ProviderOutageTicket, row.id):
                release(deferred, now, 'linked')
            elif not _authorized(db.session.get(ProviderOutageAutomation, provider.id), provider):
                release(deferred, now, 'disabled')
            else:
                _automatic_ticket(provider, row, now=now)
        db.session.commit()


def configure(provider_id):
    if not can_automate():
        abort(403)
    admin_csrf()
    op = request.form.get('action')
    if op not in ('enable', 'disable'):
        abort(400)
    provider = _visible_providers_query().filter(
        Provider.organization_id.in_(scope_ids()), Provider.id == provider_id).with_for_update().first_or_404()
    rule = db.session.get(ProviderOutageAutomation, provider.id)
    if op == 'enable':
        if not rule:
            rule = ProviderOutageAutomation(provider_id=provider.id)
            db.session.add(rule)
        rule.organization_id = provider.organization_id
        rule.actor_id = get_current_user().id
    elif rule:
        db.session.delete(rule)
    user = get_current_user()
    db.session.add(AuditEvent(organization_id=provider.organization_id, actor_id=user.id,
                              actor=user.username, resource='provider_outage_automation',
                              record_id=provider.id, action=op))
    db.session.commit()
    flash('Автоматические заявки интернет-канала настроены.', 'success')
    return redirect(url_for('sites.provider_outages'), 303)


def confirm_outage(outage_id):
    if not can_manage():
        abort(403)
    admin_csrf()
    if cause() != 'provider_confirmed':
        abort(400, description='Требуется подтверждение провайдера.')
    candidate = visible_outages().filter_by(id=outage_id).first_or_404()
    provider = _visible_providers_query().filter(Provider.organization_id == candidate.organization_id,
                                                 Provider.id == candidate.provider_id).with_for_update().first_or_404()
    row = visible_outages().filter_by(id=outage_id).populate_existing().with_for_update().first_or_404()
    if row.ended_at is not None:
        abort(409)
    if row.cause != 'provider_confirmed':
        row.cause = 'provider_confirmed'
        audit(row, 'confirm')
        _automatic_ticket(provider, row)
    db.session.commit()
    return redirect(url_for('sites.provider_outages'), 303)


def journal():
    ids = scope_ids()
    if ids is None:
        abort(403)
    providers = _visible_providers_query().filter(Provider.organization_id.in_(ids)).with_entities(
        Provider.id, Provider.name, Provider.object_location, Provider.organization_id
    ).order_by(Provider.name, Provider.id).all()
    active = visible_outages().filter(ProviderOutage.ended_at.is_(None)).order_by(ProviderOutage.started_at).all()
    history = visible_outages().filter(ProviderOutage.ended_at.is_not(None)).order_by(
        ProviderOutage.started_at.desc(), ProviderOutage.id.desc()).paginate(page=request.args.get('page', 1, type=int),
                                                                             per_page=50, error_out=False)
    automation = {rule.provider_id for rule in ProviderOutageAutomation.query.filter(
        ProviderOutageAutomation.organization_id.in_(ids))}
    rows = active + history.items
    links = {link.outage_id: link.ticket_id for link in ProviderOutageTicket.query.filter(
        ProviderOutageTicket.outage_id.in_([r.id for r in rows]))}
    tickets = {t.id: t for t in visible_tickets().filter(Ticket.id.in_(
        [tid for tid in links.values() if tid])).all()} if links else {}
    now = now_utc()
    recurrence = {(pid, oid): count for pid, oid, count in visible_outages().filter(
        ProviderOutage.provider_id.in_([row.provider_id for row in rows]),
        or_(ProviderOutage.ended_at.is_(None), ProviderOutage.ended_at >= now - timedelta(days=30))
    ).with_entities(ProviderOutage.provider_id, ProviderOutage.organization_id, func.count()).group_by(
        ProviderOutage.provider_id, ProviderOutage.organization_id)}
    response = make_response(render_template('sites/provider_outages.html', providers=providers, active=active,
                              history=history, can_manage=can_manage(), csrf=browser_csrf_token(),
                              can_automate=can_automate(), automation=automation, recurrence=recurrence,
                              links=links, tickets=tickets, duration=duration_text, now=now,
                              maintenance=deferrals_for('provider', rows, now),
                              request_keys={p.id: str(uuid4()) for p in providers}))
    response.cache_control.no_store = True
    return response


def open_outage(provider_id):
    if not can_manage():
        abort(403)
    admin_csrf()
    ids = scope_ids()
    provider = _visible_providers_query().filter(Provider.organization_id.in_(ids),
                 Provider.id == provider_id).with_for_update().first_or_404()
    try:
        key = str(UUID(request.form.get('request_key', '')))
    except ValueError:
        abort(400)
    existing = visible_outages().filter_by(request_key=key, provider_id=provider.id).first()
    if existing:
        return redirect(url_for('sites.provider_outages'), 303)
    if ProviderOutage.query.filter_by(provider_id=provider.id, ended_at=None).first():
        abort(409, description='У этого канала уже есть незакрытая запись.')
    started = stamp('started_at')
    if ProviderOutage.query.filter_by(provider_id=provider.id).filter(
            ProviderOutage.ended_at > started).first():
        abort(409, description='Указанный интервал пересекается с предыдущей записью.')
    row = ProviderOutage(provider_id=provider.id, organization_id=provider.organization_id,
                         provider_name=provider.name, started_at=started, cause=cause(),
                         opened_by=get_current_user().id, request_key=key)
    db.session.add(row)
    try:
        db.session.flush()
        audit(row, 'open')
        observe_planned('provider', row, provider.id, now_utc())
        _automatic_ticket(provider, row)
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, description='Запись уже существует. Обновите журнал.')
    flash('Недоступность канала зарегистрирована.', 'success')
    return redirect(url_for('sites.provider_outages'), 303)


def close_outage(outage_id):
    if not can_manage():
        abort(403)
    admin_csrf()
    row = visible_outages().filter_by(id=outage_id).with_for_update().first_or_404()
    if row.ended_at is not None:
        return redirect(url_for('sites.provider_outages'), 303)
    ended = stamp('ended_at')
    if ended < row.started_at:
        abort(400, description='Время окончания раньше начала.')
    final_cause = cause()
    revised = row.cause == 'provider_confirmed' and final_cause == 'unknown'
    row.ended_at, row.cause, row.closed_by = ended, final_cause, get_current_user().id
    audit(row, 'close')
    release(matching_deferral('provider', row, row.provider_id), now_utc(), 'closed')
    link = db.session.get(ProviderOutageTicket, row.id)
    if link:
        add_observation(link.ticket_id, row.organization_id, now_utc(), 'provider_monitoring',
                        'Восстановление интернет-канала зарегистрировано сотрудником; статус заявки не изменён'
                        + ('; причина пересмотрена и не подтверждена' if revised else ''))
    db.session.commit()
    flash('Восстановление канала зарегистрировано.', 'success')
    return redirect(url_for('sites.provider_outages'), 303)


def summary(org_ids, start, now):
    ids = scope_ids(org_ids)
    if ids is None:
        return None
    result = {}
    for oid, provider_id, began, ended, reason in db.session.query(
            ProviderOutage.organization_id, ProviderOutage.provider_id, ProviderOutage.started_at,
            ProviderOutage.ended_at, ProviderOutage.cause).filter(
            ProviderOutage.organization_id.in_(ids), ProviderOutage.started_at < now,
            (ProviderOutage.ended_at.is_(None)) | (ProviderOutage.ended_at > start)):
        duration = int((min(ended or now, now) - max(began, start)).total_seconds())
        if duration < 0:
            continue
        row = result.setdefault(oid, dict(events=0, open=0, seconds=0, confirmed_seconds=0, channels=set()))
        row['events'] += 1
        row['open'] += int(ended is None)
        row['seconds'] += duration
        row['confirmed_seconds'] += duration if reason == 'provider_confirmed' else 0
        row['channels'].add(provider_id)
    return result
