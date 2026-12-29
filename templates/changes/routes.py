"""Approval workflow. Organization comes only from the authenticated selection."""
import re
from datetime import datetime, timedelta
from hashlib import sha256

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from sqlalchemy import and_, or_

from models import AuditEvent, Device, KKMIncidentWatch, KKMRegistryObject, Organization, Provider, SITE_LINKS, Site, db
from templates.auth.admin_scope import admin_csrf
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import ALL_ORGANIZATIONS, selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from .models import Change, ChangeAsset, ChangeDeferral, ChangeEvent
from .service import changes_storage_ready, utcnow

changes_bp = Blueprint('changes', __name__, url_prefix='/changes')
STATES = {'draft': 'Черновик', 'review': 'На согласовании', 'approved': 'Согласовано',
          'in_progress': 'В работе', 'completed': 'Завершено', 'rollback': 'Выполнен откат',
          'cancelled': 'Отменено'}
RISKS = {'low': 'Низкий', 'medium': 'Средний', 'high': 'Высокий'}
KINDS = {'device': 'Устройство', 'provider': 'Интернет-канал', 'kkm': 'ККМ'}
MAX_ASSETS = 50
MAX_CHECKS = 30
MAX_WINDOW = timedelta(days=7)
CONTRIBUTORS = ('create', 'edit', 'submit')


def rights():
    return {getattr(p, 'value', p) for p in get_current_user_permissions()}


def can_manage():
    return 'change_manage' in rights()


def can_approve():
    return 'change_approve' in rights()


@changes_bp.before_request
def access():
    if request.method == 'POST':
        request.max_content_length = 65536
    if not is_module_enabled('changes'):
        abort(404)
    if not get_current_user():
        abort(401)
    if 'change_read' not in rights():
        abort(403)
    if request.method == 'POST':
        from templates.auth.admin_scope import lock_admin_changes
        if 'change_read' not in lock_admin_changes():
            abort(403)
    if not changes_storage_ready():
        abort(503, description='Хранилище плановых работ временно недоступно.')


def selected_org(*, allow_prompt=False):
    orgs, selected = selected_organization_scope()
    if selected == ALL_ORGANIZATIONS or selected is None or len(orgs) != 1:
        if allow_prompt:
            return None
        abort(403, description='Сначала выберите конкретную организацию.')
    return orgs[0]


def scoped(org, change_id, *, lock=False):
    query = Change.query.filter_by(id=change_id, organization_id=org.id)
    if lock:
        query = query.populate_existing().with_for_update()
    return query.first_or_404()


def form_value(name, maximum, *, required=True):
    vals = request.form.getlist(name)
    if len(vals) > 1:
        abort(400)
    value = vals[0].strip() if vals else ''
    if len(value) > maximum or (required and not value) or '\x00' in value:
        abort(400, description='Проверьте заполнение и длину полей.')
    return value


def parse_stamp(name):
    value = form_value(name, 16)
    if not re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}', value, flags=re.ASCII):
        abort(400, description='Укажите время в UTC с точностью до минуты.')
    try:
        return datetime.strptime(value, '%Y-%m-%dT%H:%M')
    except ValueError:
        abort(400, description='Некорректная дата.')


def usable_window(start, end, now):
    if (start < now.replace(second=0, microsecond=0) or end <= start or end-start > MAX_WINDOW
            or end > now+timedelta(days=365)):
        abort(400, description='Окно должно быть в будущем (UTC), не более 7 суток и в пределах года.')


def asset_binding(org_id, kind, value, *, verify_choices=False):
    """No plaintext KKM connection settings, no cross-organizational lookup."""
    perms = rights() if verify_choices else None
    if kind in ('device', 'provider'):
        if not re.fullmatch(r'[1-9][0-9]{0,9}', value) or int(value) > 2147483647:
            abort(400)
        module = 'devices' if kind == 'device' else 'providers'
        if not is_module_enabled(module) or (verify_choices and module+'_read' not in perms and module+'_manage' not in perms):
            abort(403)
        if kind == 'provider' and verify_choices:
            from templates.providers.providers import _visible_providers_query
            row = _visible_providers_query().filter_by(id=int(value), organization_id=org_id).first()
        else:
            model = Device if kind == 'device' else Provider
            row = model.query.filter_by(id=int(value), organization_id=org_id).first()
        if not row:
            abort(404, description='Актив не найден в выбранной организации.')
        return ChangeAsset(kind=kind, resource_id=value, organization_id=org_id, label=row.name[:250])
    if kind != 'kkm' or not re.fullmatch(r'[\w.-]{1,128}', value):
        abort(400)
    if not is_module_enabled('kkm') or not is_module_enabled('sites') or (verify_choices and (
            not {'sites_read', 'organizations_manage_all'}.issubset(perms) or not {'kkm_read','kkm_manage'}.intersection(perms))):
        abort(403)
    watch = KKMIncidentWatch.query.filter_by(object_id=value, organization_id=org_id).first()
    row = db.session.get(KKMRegistryObject, value) if watch else None
    links = SITE_LINKS['kkm']
    ids = db.session.execute(db.select(links.c.site_id).where(links.c.resource_id == value).limit(2)).scalars().all()
    site = Site.query.filter_by(id=watch.site_id, organization_id=org_id, archived=False).first() if watch else None
    if (not row or not site or ids != [site.id]
            or watch.revision != sha256(row.encrypted_data.encode()).hexdigest()):
        abort(404, description='Требуется действующая однозначная привязка наблюдения ККМ.')
    return ChangeAsset(kind=kind, resource_id=value, organization_id=org_id,
                       label=f'{site.name} · {value}'[:250], site_id=site.id, binding_revision=watch.revision)


def parse_assets(org):
    vals = request.form.getlist('assets')
    if not 1 <= len(vals) <= MAX_ASSETS or len(set(vals)) != len(vals):
        abort(400, description='Выберите от 1 до 50 разных активов.')
    result = []
    for value in vals:
        if ':' not in value or len(value) > 140:
            abort(400)
        kind, identifier = value.split(':', 1)
        result.append(asset_binding(org.id, kind, identifier, verify_choices=True))
    return result


def validated_plan(org, now):
    start, end = parse_stamp('window_start'), parse_stamp('window_end')
    usable_window(start, end, now)
    raw = form_value('checklist', MAX_CHECKS*301)
    checks = [line.strip() for line in raw.splitlines() if line.strip()]
    if not 1 <= len(checks) <= MAX_CHECKS or any(len(line) > 300 for line in checks) or len(checks) != len(set(checks)):
        abort(400, description='Нужны 1–30 неповторяющихся строк чек-листа до 300 символов.')
    risk = form_value('risk', 8)
    if risk not in RISKS:
        abort(400)
    fields = dict(title=form_value('title', 200), risk=risk, risk_reason=form_value('risk_reason', 2000),
                  impact=form_value('impact', 4000), plan=form_value('plan', 4000),
                  rollback_plan=form_value('rollback_plan', 4000),
                  window_start=start, window_end=end, checklist=[{'text': line, 'done': False} for line in checks])
    return fields, parse_assets(org)


def record(row, action, actor, now, note=''):
    snapshot = None
    if action in ('submit', 'approve'):
        snapshot = dict(title=row.title, risk=row.risk, risk_reason=row.risk_reason,
                        impact=row.impact, plan=row.plan, rollback_plan=row.rollback_plan,
                        checklist=[item['text'] for item in row.checklist],
                        window_start=row.window_start.isoformat(), window_end=row.window_end.isoformat(),
                        assets=[dict(kind=a.kind, resource_id=a.resource_id, label=a.label) for a in row.assets])
    db.session.add(ChangeEvent(change_id=row.id, organization_id=row.organization_id,
                               actor_id=actor.id, actor=actor.username[:100], action=action,
                               note=note, created_at=now, revision=row.revision, snapshot=snapshot))
    db.session.add(AuditEvent(organization_id=row.organization_id, actor_id=actor.id,
                              actor=actor.username[:100], resource='change', record_id=row.id, action=action))


def contributed(row, uid):
    return row.creator_id == uid or ChangeEvent.query.filter(
        ChangeEvent.change_id == row.id, ChangeEvent.organization_id == row.organization_id,
        ChangeEvent.actor_id == uid, ChangeEvent.action.in_(CONTRIBUTORS)).first() is not None


def verify_bindings(row):
    if not row.assets:
        abort(409)
    for asset in row.assets:
        if asset.organization_id != row.organization_id:
            abort(409)
        current = asset_binding(row.organization_id, asset.kind, asset.resource_id)
        if (asset.site_id, asset.binding_revision) != (current.site_id, current.binding_revision):
            abort(409, description='Привязка актива изменилась. Верните план в черновик.')


def conflict(row):
    # Organization-row lock serializes independent approvals selecting the
    # same asset. Draft edits never reserve an asset. All approvals use this
    # order after locking their own change; no monitor operation locks orgs.
    Organization.query.filter_by(id=row.organization_id).with_for_update().first_or_404()
    keys = [and_(ChangeAsset.kind == a.kind, ChangeAsset.resource_id == a.resource_id) for a in row.assets]
    return Change.query.join(ChangeAsset, ChangeAsset.change_id == Change.id).filter(
        Change.organization_id == row.organization_id, Change.id != row.id,
        Change.status.in_(('approved', 'in_progress')), Change.window_start < row.window_end,
        Change.window_end > row.window_start, ChangeAsset.organization_id == row.organization_id,
        or_(*keys)).first() is not None


def check_revision(row):
    supplied = form_value('revision', 10)
    if not re.fullmatch(r'[1-9][0-9]{0,9}', supplied) or int(supplied) != row.revision:
        abort(409, description='План уже изменён. Обновите страницу.')


def choices(org, row=None):
    """Bounded search; include previously selected choices in a draft."""
    term = request.args.get('q', '').strip()[:100]
    out = {}
    perms = rights()
    if {'devices_read','devices_manage'}.intersection(perms) and is_module_enabled('devices'):
        query = Device.query.filter_by(organization_id=org.id)
        if term:
            query = query.filter(Device.name.ilike('%'+term.replace('%','\\%').replace('_','\\_')+'%', escape='\\'))
        for asset in query.order_by(Device.name, Device.id).limit(300):
            out['device:'+str(asset.id)] = 'Устройство · '+asset.name
    if {'providers_read','providers_manage'}.intersection(perms) and is_module_enabled('providers'):
        from templates.providers.providers import _visible_providers_query
        query = _visible_providers_query().filter(Provider.organization_id == org.id)
        if term:
            query = query.filter(Provider.name.ilike('%'+term.replace('%','\\%').replace('_','\\_')+'%', escape='\\'))
        for asset in query.order_by(Provider.name, Provider.id).limit(300):
            out['provider:'+str(asset.id)] = 'Интернет-канал · '+asset.name
    if ({'kkm_read','kkm_manage'}.intersection(perms) and {'sites_read','organizations_manage_all'}.issubset(perms)
            and is_module_enabled('kkm') and is_module_enabled('sites')):
        query = KKMIncidentWatch.query.join(Site, Site.id == KKMIncidentWatch.site_id).filter(
            KKMIncidentWatch.organization_id == org.id, Site.organization_id == org.id, Site.archived.is_(False))
        if term:
            query = query.filter(or_(KKMIncidentWatch.object_id.ilike('%'+term+'%'), Site.name.ilike('%'+term+'%')))
        for asset in query.order_by(KKMIncidentWatch.object_id).limit(300):
            # Display only nonsecret identifier; binding is revalidated on POST.
            out['kkm:'+asset.object_id] = 'ККМ · '+asset.object_id
    for asset in row.assets if row else ():
        out.setdefault(asset.kind+':'+asset.resource_id, KINDS[asset.kind]+' · '+asset.label)
    return out, term


@changes_bp.context_processor
def common():
    return dict(states=STATES, risks=RISKS, kinds=KINDS, manage=can_manage(), approve=can_approve(),
                csrf=browser_csrf_token(), stamp=lambda d: d.strftime('%d.%m.%Y %H:%M UTC') if d else '—')


@changes_bp.get('/')
def index():
    org = selected_org(allow_prompt=True)
    view = request.args.get('status', 'all')
    if view not in ('all', *STATES):
        abort(400)
    if org is None:
        return render_template('changes/index.html', organization=None)
    q = Change.query.filter_by(organization_id=org.id)
    if view != 'all':
        q = q.filter_by(status=view)
    page = q.order_by(Change.window_start.desc(), Change.id.desc()).paginate(
        page=max(1, request.args.get('page', 1, type=int)), per_page=30, error_out=False)
    return render_template('changes/index.html', organization=org, page=page, view=view, now=utcnow())


@changes_bp.route('/new', methods=['GET', 'POST'])
def new():
    if not can_manage():
        abort(403)
    org = selected_org()
    if request.method == 'GET':
        assets, q = choices(org)
        return render_template('changes/edit.html', organization=org, change=None, assets=assets, q=q)
    admin_csrf()
    now = utcnow()
    fields, assets = validated_plan(org, now)
    row = Change(organization_id=org.id, creator_id=get_current_user().id,
                 status='draft', revision=1, created_at=now, updated_at=now, **fields)
    row.assets = assets
    db.session.add(row)
    db.session.flush()
    record(row, 'create', get_current_user(), now)
    db.session.commit()
    return redirect(url_for('changes.detail', change_id=row.id), 303)


@changes_bp.route('/<int:change_id>/edit', methods=['GET', 'POST'])
def edit(change_id):
    if not can_manage():
        abort(403)
    org = selected_org()
    row = scoped(org, change_id, lock=request.method == 'POST')
    if row.status != 'draft':
        abort(409)
    if request.method == 'GET':
        assets, q = choices(org, row)
        return render_template('changes/edit.html', organization=org, change=row, assets=assets, q=q)
    admin_csrf()
    check_revision(row)
    now = utcnow()
    fields, assets = validated_plan(org, now)
    for key, value in fields.items():
        setattr(row, key, value)
    row.assets.clear()
    db.session.flush()
    row.assets = assets
    row.updated_at = now
    row.revision += 1
    record(row, 'edit', get_current_user(), now)
    db.session.commit()
    return redirect(url_for('changes.detail', change_id=row.id), 303)


@changes_bp.get('/<int:change_id>')
def detail(change_id):
    org = selected_org()
    row = scoped(org, change_id)
    events = ChangeEvent.query.filter_by(change_id=row.id, organization_id=org.id).order_by(
        ChangeEvent.id.desc()).limit(100).all()
    deferrals = ChangeDeferral.query.filter_by(change_id=row.id, organization_id=org.id).order_by(
        ChangeDeferral.deferred_at.desc()).limit(100).all()
    return render_template('changes/detail.html', change=row, organization=org, events=events,
                           deferrals=deferrals, own=contributed(row, get_current_user().id), now=utcnow())


@changes_bp.post('/<int:change_id>/action')
def action(change_id):
    admin_csrf()
    org = selected_org()
    row = scoped(org, change_id, lock=True)
    check_revision(row)
    op = form_value('action', 24)
    actor = get_current_user()
    now = utcnow()
    if op in ('approve', 'return'):
        if not can_approve():
            abort(403)
    elif not can_manage():
        abort(403)
    note = ''
    if op == 'submit' and row.status == 'draft':
        usable_window(row.window_start, row.window_end, now)
        verify_bindings(row)
        row.status = 'review'
    elif op == 'approve' and row.status == 'review':
        if contributed(row, actor.id):
            abort(403, description='Автор, редактор или отправитель плана не может его согласовать.')
        if now >= row.window_end:
            abort(409)
        verify_bindings(row)
        if conflict(row):
            abort(409, description='Окно пересекается с согласованным изменением этого актива.')
        row.status, row.approved_by, row.approved_at = 'approved', actor.id, now
    elif op == 'return' and row.status in ('review','approved'):
        if contributed(row, actor.id):
            abort(403)
        note = form_value('note', 1000)
        row.status, row.approved_by, row.approved_at = 'draft', None, None
    elif op == 'withdraw' and row.status == 'review':
        row.status = 'draft'
    elif op == 'start' and row.status == 'approved':
        if not row.approved_by or not row.approved_at or not row.window_start <= now < row.window_end:
            abort(409, description='Работы можно начать только в согласованном окне.')
        verify_bindings(row)
        row.status, row.started_at = 'in_progress', now
    elif op == 'check' and row.status == 'in_progress':
        raw = form_value('check', 3)
        if not re.fullmatch(r'[0-9]{1,2}', raw) or int(raw) >= len(row.checklist):
            abort(400)
        idx = int(raw)
        checked = form_value('done', 3)
        if checked not in ('yes','no'):
            abort(400)
        checklist = [dict(item) for item in row.checklist]
        checklist[idx]['done'] = checked == 'yes'
        row.checklist = checklist
        note = f'{idx+1}: '+('выполнен' if checked == 'yes' else 'снят')
    elif op == 'complete' and row.status == 'in_progress':
        if not row.checklist or not all(item['done'] for item in row.checklist):
            abort(409, description='Перед завершением отметьте чек-лист.')
        note = form_value('note', 1000)
        row.status, row.ended_at = 'completed', now
    elif op == 'rollback' and row.status == 'in_progress':
        note = form_value('note', 1000)
        row.status, row.ended_at = 'rollback', now
    elif op == 'cancel' and row.status in ('draft','review','approved'):
        note = form_value('note', 1000)
        row.status, row.ended_at = 'cancelled', now
    else:
        abort(409, description='Действие недоступно для текущего статуса.')
    row.updated_at = now
    row.revision += 1
    record(row, op, actor, now, note)
    db.session.commit()
    flash('Изменение сохранено.', 'success')
    return redirect(url_for('changes.detail', change_id=row.id), 303)
