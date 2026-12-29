"""Organization-scoped administration for explicitly enabled task schedules."""
from datetime import date, timedelta

from flask import (
    Blueprint,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from models import Permission, RolePermission, User, UserRole, db
from templates.auth.admin_scope import admin_csrf, user_right_names
from templates.auth.session_security import browser_csrf_token
from templates.base.list_pagination import list_page
from templates.base.module_registry import is_module_enabled
from templates.base.organization_utils import selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions
from templates.recurring_tasks.models import RecurringTaskOccurrence as Occurrence
from templates.recurring_tasks.models import RecurringTaskTemplate as Template
from templates.recurring_tasks.service import (
    ASSIGNEE_RIGHTS,
    BLOCK_REASONS,
    CADENCES,
    KINDS,
    MANAGE,
    PRIORITIES,
    READ,
    active_escalations,
    actor_org_allowed,
    assignee_valid,
    lock_role_rows,
    utcnow,
)
from templates.roles.permissions import Permissions

recurring_tasks_bp = Blueprint('recurring_tasks', __name__, url_prefix='/recurring-tasks')


def _rights():
    user = get_current_user()
    return user_right_names(user.id) if user and user.is_active else set()


@recurring_tasks_bp.before_request
def authorize():
    if not (is_module_enabled('todo') and is_module_enabled('recurring_tasks')):
        abort(404)
    user = get_current_user()
    if not user:
        abort(401)
    if request.method == 'POST':
        # No worker trigger in the web application. Serialize scheduling
        # configuration against role/user administration and template generation.
        limit = 64 * 1024
        request.max_content_length = min(request.max_content_length or limit, limit)
        request.max_form_memory_size = min(request.max_form_memory_size or limit, limit)
        if request.content_length is not None and request.content_length > limit:
            abort(413)
        lock_role_rows()
        db.session.refresh(user)
        if not user.is_active:
            abort(401)
        rights = _rights()
        g._cached_permissions = [p for p in Permissions if p.value in rights]
        if MANAGE not in rights:
            abort(403)
        admin_csrf()
    elif not {READ, MANAGE}.intersection(_rights()):
        abort(403)


def _organizations():
    return selected_organization_scope()[0]


def _scope():
    return Template.query.filter(Template.organization_id.in_([o.id for o in _organizations()]))


def _record(record_id):
    query = _scope().filter(Template.id == record_id)
    if request.method == 'POST':
        query = query.with_for_update(of=Template)
    return query.first_or_404()


def _eligible_users(organizations):
    ids = [org.id for org in organizations]
    eligible = (select(UserRole.user_id).join(RolePermission, RolePermission.role_id == UserRole.role_id)
                .join(Permission, Permission.id == RolePermission.permission_id)
                .where(Permission.name.in_(ASSIGNEE_RIGHTS)))
    return (User.query.filter(User.organization_id.in_(ids), User.is_active.is_(True), User.id.in_(eligible))
            .order_by(User.username, User.id).limit(3000).all())


def _commit():
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        abort(409, description='Не удалось сохранить расписание; проверьте данные и обновите страницу.')


def _integer(name, minimum, maximum):
    raw = request.form.get(name, '')
    if not raw.isascii() or not raw.isdigit() or len(raw) > 10:
        abort(400, description='Проверьте числовые поля расписания.')
    result = int(raw)
    if not minimum <= result <= maximum:
        abort(400, description='Проверьте диапазон числовых полей расписания.')
    return result


def _choice(name, values, default=None):
    value = request.form.get(name, default)
    if value not in values:
        abort(400, description='Проверьте выбранные параметры расписания.')
    return value


def _text(name, maximum, optional=False):
    value = request.form.get(name, '').strip()
    if len(value) > maximum or '\x00' in value or (not value and not optional):
        abort(400, description='Проверьте длину и формат названия или описания.')
    return value


def _version(template):
    if _integer('version', 1, 2147483647) != template.version:
        abort(409, description='Расписание изменилось. Обновите страницу.')


def _values(template=None):
    actor = get_current_user()
    rights = _rights()
    organization_id = _integer('organization_id', 1, 2147483647)
    if organization_id not in {o.id for o in _organizations()} or not actor_org_allowed(actor, organization_id, rights):
        abort(403)
    if template and template.organization_id != organization_id:
        abort(400, description='Организация расписания не меняется. Создайте новое расписание.')
    assignee_id = _integer('assignee_id', 1, 2147483647)
    assignee = (User.query.filter_by(id=assignee_id, organization_id=organization_id)
                .with_for_update(of=User).first())
    if not assignee_valid(assignee, organization_id):
        abort(400, description='Выберите активного ответственного с доступом к задачам этой организации.')
    raw = request.form.get('next_run', '')
    try:
        next_run = date.fromisoformat(raw)
    except ValueError:
        abort(400, description='Укажите корректную дату UTC.')
    today = utcnow().date()
    # Do not let an erroneous ancient date create a multi-decade task flood.
    if next_run.isoformat() != raw or not today - timedelta(days=366) <= next_run <= today + timedelta(days=3650):
        abort(400, description='Дата должна быть не ранее одного года назад и не позже десяти лет.')
    cadence = _choice('cadence', CADENCES)
    anchor = next_run.day
    if template and template.cadence == cadence and template.next_run == next_run:
        # Preserve Jan 31 -> Feb 28 -> Mar 31 on an unrelated edit.
        anchor = template.anchor_day
    return {'organization_id': organization_id, 'title': _text('title', 200),
                'description': _text('description', 5000, optional=True), 'kind': _choice('kind', KINDS),
                'priority': _choice('priority', PRIORITIES, 'средний'), 'cadence': cadence,
                'anchor_day': anchor, 'due_days': _integer('due_days', 0, 365), 'next_run': next_run,
                'assignee_id': assignee_id, 'enabled': _choice('enabled', {'0', '1'}, '1') == '1',
                'escalation_enabled': _choice('escalation_enabled', {'0', '1'}, '1') == '1'}


@recurring_tasks_bp.context_processor
def common():
    rights = _rights()
    task_rights = {p.value for p in get_current_user_permissions()}
    return {'can_manage': MANAGE in rights, 'can_open_todo': bool({'todo_read', 'todo_manage', 'todo_assigned_work'}.intersection(task_rights)),
                'csrf': browser_csrf_token(), 'cadences': CADENCES, 'kinds': KINDS,
                'priorities': PRIORITIES, 'block_reasons': BLOCK_REASONS, 'today': utcnow().date()}


@recurring_tasks_bp.get('/')
def index():
    orgs = _organizations()
    ids = [o.id for o in orgs]
    query = _scope().order_by(Template.enabled.desc(), Template.next_run, Template.id)
    return render_template('recurring_tasks/index.html', page=list_page(query),
                           escalated_count=active_escalations(ids).count())


@recurring_tasks_bp.route('/new', methods=['GET', 'POST'])
def create():
    if MANAGE not in _rights():
        abort(403)
    if request.method == 'POST':
        record = Template(**_values(), creator_id=get_current_user().id)
        db.session.add(record)
        _commit()
        flash('Расписание создано. Рабочий процесс создаст задачи в указанный срок.', 'success')
        return redirect(url_for('recurring_tasks.detail', record_id=record.id))
    organizations = _organizations()
    return render_template('recurring_tasks/form.html', record=None, organizations=organizations,
                           users=_eligible_users(organizations))


@recurring_tasks_bp.get('/<int:record_id>')
def detail(record_id):
    record = _record(record_id)
    query = Occurrence.query.filter_by(template_id=record.id, organization_id=record.organization_id)
    return render_template('recurring_tasks/detail.html', record=record,
                           page=list_page(query.order_by(Occurrence.scheduled_on.desc(), Occurrence.id.desc())))


@recurring_tasks_bp.route('/<int:record_id>/edit', methods=['GET', 'POST'])
def edit(record_id):
    if MANAGE not in _rights():
        abort(403)
    record = _record(record_id)
    if request.method == 'POST':
        _version(record)
        for key, value in _values(record).items():
            setattr(record, key, value)
        if _choice('takeover', {'0', '1'}, '0') == '1':
            # Explicit new scheduling authority; previously generated tasks
            # retain their original author and duty assignment.
            record.creator_id = get_current_user().id
        record.blocked_reason = None
        record.retry_after = None
        record.version += 1
        _commit()
        flash('Расписание изменено. Уже созданные задачи не меняются.', 'success')
        return redirect(url_for('recurring_tasks.detail', record_id=record.id))
    organizations = [o for o in _organizations() if o.id == record.organization_id]
    return render_template('recurring_tasks/form.html', record=record, organizations=organizations,
                           users=_eligible_users(organizations))


@recurring_tasks_bp.post('/<int:record_id>/enabled')
def enabled(record_id):
    record = _record(record_id)
    _version(record)
    record.enabled = _choice('enabled', {'0', '1'}) == '1'
    record.version += 1
    record.retry_after = None
    _commit()
    flash('Расписание включено.' if record.enabled else 'Расписание отключено. Созданные задачи сохранены.', 'success')
    return redirect(url_for('recurring_tasks.detail', record_id=record.id))
