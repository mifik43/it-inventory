"""Authenticated, manually observed circuit outages; no probe or inferred ISP cause."""
from datetime import datetime, timezone
from uuid import UUID, uuid4

from flask import abort, request, render_template, make_response, redirect, url_for, flash
from sqlalchemy.exc import IntegrityError

from models import AuditEvent, Provider, ProviderOutage, db
from templates.auth.admin_scope import admin_csrf
from templates.auth.session_security import browser_csrf_token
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
    response = make_response(render_template('sites/provider_outages.html', providers=providers, active=active,
                              history=history, can_manage=can_manage(), csrf=browser_csrf_token(),
                              now=now_utc(), request_keys={p.id: str(uuid4()) for p in providers}))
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
    row.ended_at, row.cause, row.closed_by = ended, cause(), get_current_user().id
    audit(row, 'close')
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
