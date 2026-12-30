"""Scoped checklist endpoints: no user, role, credential or equipment changes."""

from flask import Blueprint, abort, redirect, render_template, request, url_for
from sqlalchemy import or_
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import lazyload

from models import Device, Organization, User, db
from templates.auth import admin_scope as access
from templates.auth.session_security import browser_csrf_token
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import (
    get_user_visible_organizations,
    selected_organization_scope,
)
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.employee_lifecycle.models import EmployeeLifecycle as Case
from templates.employee_lifecycle.models import EmployeeLifecycleEvent as Event
from templates.employee_lifecycle.models import EmployeeLifecycleStep as Step
from templates.employee_lifecycle.models import utcnow
from templates.employee_lifecycle.workflow import (
    KINDS,
    STATES,
    STEPS,
    TEMPLATES,
    source_assets,
    verify,
    verify_closure,
)

employee_lifecycle_bp = Blueprint('employee_lifecycle', __name__, url_prefix='/employee-lifecycle')


def names():
    return {p.value for p in get_current_user_permissions()}


def allowed():
    return {'users_read', 'employee_lifecycle_read'}.issubset(names())


def can_manage():
    return {'users_read', 'users_manage', 'employee_lifecycle_read', 'employee_lifecycle_manage'}.issubset(names())


def can_confirm():
    return can_manage() and 'employee_lifecycle_approve' in names()


@employee_lifecycle_bp.before_request
def authorize():
    if not is_module_enabled('employee_lifecycle') or not is_module_enabled('users'):
        abort(404)
    if not get_current_user():
        abort(401)
    if not allowed():
        abort(403)
    if request.method == 'POST':
        if not can_manage():
            abort(403)
        access.admin_csrf()


def scope():
    selected, _ = selected_organization_scope()
    visible = [o for o in get_user_visible_organizations(get_current_user()) if isinstance(o, Organization)]
    return {o.id for o in selected}, {o.id for o in visible}


def scoped():
    selected, visible = scope()
    return Case.query.filter(
        Case.organization_id.in_(visible),
        or_(Case.destination_org_id.is_(None), Case.destination_org_id.in_(visible)),
        or_(Case.organization_id.in_(selected), Case.destination_org_id.in_(selected)),
    )


def number(key, optional=False, limit=2147483647):
    vals = request.form.getlist(key)
    if optional and vals in ([], ['']):
        return None
    if len(vals) != 1 or not vals[0].isascii() or not vals[0].isdigit() or len(vals[0]) > 12:
        abort(400, description='Проверьте числовые поля формы.')
    value = int(vals[0])
    if not 0 < value <= limit:
        abort(400)
    return value


def fields(*expected):
    if set(request.form) - {'csrf_token', *expected} or any(len(request.form.getlist(k)) != 1 for k in request.form):
        abort(400, description='Неизвестные или повторяющиеся поля.')


def require_confirm():
    if request.form.get('confirm') != '1':
        abort(400, description='Подтвердите действие.')


def rights(approve=False):
    current = access.lock_admin_changes()
    required = {'users_read', 'users_manage', 'employee_lifecycle_read', 'employee_lifecycle_manage'}
    if approve:
        required.add('employee_lifecycle_approve')
    if not required.issubset(current):
        abort(403)
    return current


def employee(uid, organizations, current, *, lock=False):
    q = User.query.filter(User.id == uid, User.organization_id.in_(organizations))
    if lock:
        q = q.with_for_update()
    row = q.first_or_404()
    if not access.can_manage_target(row, current):
        abort(403)
    return row


def assignee(uid, organizations):
    row = User.query.filter(User.id == uid, User.organization_id.in_(organizations), User.is_active.is_(True)).first_or_404()
    return row


def orgs(case):
    return {case.organization_id, case.destination_org_id} - {None}


def event(case, action, step=None):
    actor = get_current_user()
    db.session.add(Event(case_id=case.id, action=action, actor_id=actor.id, actor_name=actor.username,
                         step_code=step, assignee_id=case.assignee_id if action in ('create', 'reassign') else None))
    # The scoped journal records both organizations by case, while the general audit
    # stores only source identifiers, without personal details or evidence text.
    access.admin_event('employee_lifecycle', case.id, action, case.organization_id)


def commit(case):
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, description='Запись изменилась или уже есть активный процесс сотрудника.')
    return redirect(url_for('employee_lifecycle.detail', case_id=case.id))


@employee_lifecycle_bp.context_processor
def common():
    return {'kinds': KINDS, 'states': STATES, 'steps_catalog': STEPS,
            'manage': can_manage(), 'approve': can_confirm(), 'csrf': browser_csrf_token()}


@employee_lifecycle_bp.get('/')
def index():
    state = request.args.get('state', 'active')
    if state not in STATES:
        abort(400)
    page = scoped().options(lazyload(Case.steps), lazyload(Case.events)).filter_by(state=state).order_by(Case.id.desc()).paginate(
        page=max(1, request.args.get('page', 1, type=int)), per_page=25, error_out=False)
    return render_template('employee_lifecycle/index.html', page=page, state=state)


@employee_lifecycle_bp.route('/new', methods=['GET', 'POST'])
def create():
    if not can_manage():
        abort(403)
    if request.method == 'POST':
        fields('kind', 'organization_id', 'destination_org_id', 'employee_id', 'assignee_id', 'confirm')
        require_confirm()
        current = rights()
        selected, visible = scope()
        kind = request.form.get('kind')
        source = number('organization_id')
        destination = number('destination_org_id', optional=True)
        if kind not in KINDS or (kind == 'transfer') != (destination is not None) or destination == source:
            abort(400, description='Для перевода выберите отличающуюся организацию назначения.')
        if source not in selected or (destination is not None and destination not in visible):
            abort(403)
        if kind == 'transfer' and destination not in selected:
            abort(403, description='Для межорганизационного перевода выберите режим «Все организации».')
        target = employee(number('employee_id'), {source}, current, lock=True)
        if kind == 'transfer' and not target.is_active:
            abort(409, description='Для перевода сотрудник должен быть активен.')
        owner = assignee(number('assignee_id'), {source, destination} - {None})
        if owner.id == target.id:
            abort(400, description='Сотрудник не может быть ответственным за собственный процесс.')
        row = Case(organization_id=source, destination_org_id=destination, employee_id=target.id,
                   employee_name=target.display_name[:200], assignee_id=owner.id, assignee_name=owner.display_name[:200], kind=kind)
        db.session.add(row)
        try:
            db.session.flush()
            db.session.add_all(Step(case_id=row.id, code=code, position=i) for i, code in enumerate(TEMPLATES[kind], 1))
            event(row, 'create')
        except IntegrityError:
            db.session.rollback()
            abort(409, description='У сотрудника уже есть активный процесс.')
        return commit(row)
    selected, _ = scope()
    current = access.current_right_names()
    organizations = Organization.query.filter(Organization.id.in_(selected)).order_by(Organization.name, Organization.id).all()
    filter_org = request.args.get('organization_id', type=int)
    if filter_org is not None and filter_org not in selected:
        abort(403)
    people = User.query.filter(User.organization_id.in_({filter_org} if filter_org else selected)).order_by(User.username, User.id).limit(1001).all()
    too_many = len(people) > 1000
    if too_many:
        people = []
    targets = [u for u in people if access.can_manage_target(u, current)]
    return render_template('employee_lifecycle/create.html', organizations=organizations, targets=targets,
                           assignees=[u for u in people if u.is_active], filter_org=filter_org, too_many=too_many)


@employee_lifecycle_bp.get('/<int:case_id>')
def detail(case_id):
    row = scoped().filter_by(id=case_id).first_or_404()
    target = User.query.filter(User.id == row.employee_id, User.organization_id.in_(orgs(row))).first()
    can_act = bool(can_manage() and target and access.can_manage_target(target, access.current_right_names())
                   and (row.kind != 'transfer' or orgs(row).issubset(scope()[0])))
    owners = User.query.filter(User.organization_id.in_(orgs(row)), User.is_active.is_(True),
                               User.id != row.employee_id).order_by(User.username, User.id).limit(1000).all() if can_act else []
    next_step = next((s for s in row.steps if s.state == 'pending'), None)
    warehouse_link = (can_act and {'warehouse_read', 'devices_read'}.issubset(names())
                      and is_module_enabled('warehouse') and is_module_enabled('devices')
                      and row.organization_id in scope()[0])
    blockers, more_blockers = None, False
    if warehouse_link and row.state == 'active' and row.kind in ('offboarding', 'transfer'):
        # The generic employee warehouse list follows the current organization
        # and issued movement IDs. That can omit legacy assignments and old
        # organization equipment after a transfer. Reuse the exact machine
        # check instead, within the already authorized source scope.
        rows = (source_assets(row, target, names()).with_entities(Device.id, Device.name, Device.status)
                .order_by(Device.name, Device.id).limit(26).all())
        blockers, more_blockers = rows[:25], len(rows) > 25
    return render_template('employee_lifecycle/detail.html', row=row, can_act=can_act, owners=owners, next_step=next_step,
                           user_admin_link=can_act and is_module_enabled('users') and
                           target.organization_id in scope()[0],
                           warehouse_link=warehouse_link, blockers=blockers, more_blockers=more_blockers)


@employee_lifecycle_bp.post('/<int:case_id>')
def change(case_id):
    action = request.form.get('action')
    if action not in ('confirm', 'reassign', 'complete', 'cancel'):
        abort(400)
    extra = {'confirm': ('step', 'evidence_no', 'evidence_kind'), 'reassign': ('assignee_id',), 'complete': (), 'cancel': ()}[action]
    fields('action', 'version', 'confirm', *extra)
    require_confirm()
    current = rights(approve=action in ('confirm', 'complete'))
    row = scoped().filter_by(id=case_id).with_for_update().first_or_404()
    if number('version') != row.version or row.state != 'active':
        abort(409, description='Процесс изменился или закрыт. Обновите страницу.')
    target = employee(row.employee_id, orgs(row), current, lock=True)
    if row.kind == 'transfer' and not orgs(row).issubset(scope()[0]):
        abort(403, description='Для изменения перевода выберите режим «Все организации».')
    if action == 'reassign':
        owner = assignee(number('assignee_id'), orgs(row))
        if owner.id in (target.id, row.assignee_id):
            abort(409)
        row.assignee_id, row.assignee_name = owner.id, owner.display_name[:200]
    elif action == 'confirm':
        # Revalidate the responsible employee, never auto-reassign.
        assignee(row.assignee_id, orgs(row))
        step = next((s for s in row.steps if s.state == 'pending'), None)
        if not step or request.form.get('step') != step.code or step.code not in TEMPLATES[row.kind]:
            abort(409, description='Подтвердите следующий незавершённый шаг.')
        evidence = number('evidence_no', optional=True, limit=999999999999)
        evidence_kind = request.form.get('evidence_kind') or ('act' if evidence and STEPS[step.code][1] != 'issuance' else None)
        if STEPS[step.code][1] not in ('manual', 'assets_clear', 'issuance') and (evidence is not None or evidence_kind is not None):
            abort(400)
        verify(row, target, step.code, current, evidence, evidence_kind)
        actor = get_current_user()
        step.state, step.confirmed_at = 'confirmed', utcnow()
        step.actor_id, step.actor_name, step.evidence_no, step.evidence_kind = actor.id, actor.username, evidence, evidence_kind
    elif action == 'complete':
        assignee(row.assignee_id, orgs(row))
        if tuple(s.code for s in row.steps) != TEMPLATES[row.kind] or any(s.state != 'confirmed' for s in row.steps):
            abort(409, description='Не все шаги подтверждены.')
        verify_closure(row, target, current)
        row.state, row.closed_at = 'completed', utcnow()
    else:
        row.state, row.closed_at = 'cancelled', utcnow()
    row.version += 1
    event(row, action, request.form.get('step') if action == 'confirm' else None)
    return commit(row)
