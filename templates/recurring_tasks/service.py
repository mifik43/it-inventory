"""UTC date-based recurring tasks; independent from Gunicorn workers."""
from calendar import monthrange
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import or_, select, text

from models import Organization, Role, Todo, User, db
from templates.auth.admin_scope import user_right_names
from templates.base.module_registry import is_module_enabled
from templates.recurring_tasks.models import RecurringTaskOccurrence as Occurrence
from templates.recurring_tasks.models import RecurringTaskTemplate as Template

READ = 'recurring_tasks_read'
MANAGE = 'recurring_tasks_manage'
CADENCES = {'daily': 'Ежедневно', 'weekly': 'Еженедельно', 'monthly': 'Ежемесячно'}
KINDS = {'maintenance': 'Обслуживание оборудования', 'backup': 'Проверка резервных копий',
         'license': 'Продление лицензий', 'other': 'Другая задача'}
PRIORITIES = ('низкий', 'средний', 'высокий', 'критичный')
BLOCK_REASONS = {
    'creator_unavailable': 'Автор удалён, неактивен или больше не может управлять этой организацией',
    'assignee_unavailable': 'Ответственный удалён, неактивен, переведён или больше не имеет доступа к задачам',
    'date_limit': 'Дата за пределами допустимого диапазона; измените расписание',
}
# Serialize the independent PostgreSQL worker without involving web processes.
LOCK_KEY = 731294625101
RETRY_DELAY = timedelta(minutes=15)
MAX_PER_TEMPLATE = 10
ASSIGNEE_RIGHTS = {'todo_read', 'todo_manage', 'todo_assigned_work'}


def utcnow():
    """Repository timestamps are naive UTC; presentation must label UTC."""
    return datetime.now(UTC).replace(tzinfo=None)


def advance_date(value: date, cadence: str, anchor_day: int) -> date:
    if cadence == 'daily':
        return value + timedelta(days=1)
    if cadence == 'weekly':
        return value + timedelta(days=7)
    if cadence == 'monthly':
        year = value.year + (value.month == 12)
        month = 1 if value.month == 12 else value.month + 1
        return date(year, month, min(anchor_day, monthrange(year, month)[1]))
    raise ValueError('Неизвестный период.')


def actor_org_allowed(user, org_id, rights):
    """Same hierarchy as selected_organization_scope, without a browser session."""
    if not user or not user.is_active:
        return False
    if 'organizations_manage_all' in rights:
        return db.session.get(Organization, org_id) is not None
    if user.organization_id == org_id:
        return True
    if not user.organization_id or 'organizations_manage_children' not in rights:
        return False
    # Deliberately fail closed on cycles/missing nodes, including a cycle
    # that would otherwise traverse the actor's organization.
    visited = set()
    current_id = org_id
    found = False
    while current_id is not None:
        if current_id in visited:
            return False
        visited.add(current_id)
        found |= current_id == user.organization_id
        row = db.session.get(Organization, current_id)
        if row is None:
            return False
        current_id = row.parent_id
    return found


def assignee_valid(user, organization_id):
    return bool(user and user.is_active and user.organization_id == organization_id
                and ASSIGNEE_RIGHTS.intersection(user_right_names(user.id)))


def lock_role_rows():
    """Same lock order as account/role administration."""
    db.session.execute(select(Role.id).order_by(Role.id).with_for_update()).all()


def _locked_user(user_id):
    if user_id is None:
        return None
    return db.session.execute(select(User).where(User.id == user_id)
                              .execution_options(populate_existing=True).with_for_update()).scalar_one_or_none()


def validate_template_authority(template):
    # Role rows are locked by the caller before schedule and user rows.
    actor = _locked_user(template.creator_id)
    if not actor:
        return 'creator_unavailable'
    rights = user_right_names(actor.id)
    if MANAGE not in rights or not actor_org_allowed(actor, template.organization_id, rights):
        return 'creator_unavailable'
    responsible = _locked_user(template.assignee_id)
    if not assignee_valid(responsible, template.organization_id):
        return 'assignee_unavailable'
    return None


@dataclass
class RunResult:
    created: int = 0
    escalated: int = 0
    skipped_existing: int = 0
    blocked: int = 0
    disabled: bool = False
    busy: bool = False


def active_escalations(org_ids, today=None):
    """Durable, scoped dashboard indicator; completed/deleted/moved tasks hidden."""
    now = today or utcnow().date()
    return Occurrence.query.join(Todo, Todo.id == Occurrence.todo_id).filter(
        Occurrence.organization_id.in_(org_ids),
        Todo.organization_id == Occurrence.organization_id,
        Occurrence.escalated_at.is_not(None), Todo.is_completed.is_not(True),
        Todo.status != 'выполнена', Todo.due_date < now,
    )


def run_once(*, now=None, max_templates=40, max_occurrences=50, max_escalations=50):
    """One bounded transaction; retry safely after crash or an overlapping worker.

    All changes (actual Todo, occurrence and next-run pointer) commit together.
    PostgreSQL transaction advisory lock + row locks + database uniqueness
    protect repeated starts and schedule edits. No network or notifications.
    """
    now = now or utcnow()
    if now.tzinfo is not None:
        now = now.astimezone(UTC).replace(tzinfo=None)
    today = now.date()
    max_templates = max(1, min(int(max_templates), 100))
    max_occurrences = max(1, min(int(max_occurrences), 100))
    max_escalations = max(1, min(int(max_escalations), 100))
    result = RunResult()
    try:
        if db.engine.dialect.name == 'postgresql':
            acquired = db.session.execute(text('SELECT pg_try_advisory_xact_lock(:key)'),
                                          {'key': LOCK_KEY}).scalar_one()
            if not acquired:
                result.busy = True
                db.session.rollback()
                return result
        if not (is_module_enabled('todo') and is_module_enabled('recurring_tasks')):
            result.disabled = True
            db.session.rollback()
            return result
        lock_role_rows()
        rows = (Template.query.filter(Template.enabled.is_(True), Template.next_run <= today,
                                     or_(Template.retry_after.is_(None), Template.retry_after <= now))
                .order_by(Template.next_run, Template.id)
                .limit(max_templates).with_for_update(skip_locked=True).all())
        processed = 0
        for template in rows:
            if processed >= max_occurrences:
                break
            blocked = validate_template_authority(template)
            if blocked:
                template.blocked_reason = blocked
                template.retry_after = now + RETRY_DELAY
                template.version += 1
                result.blocked += 1
                continue
            template.blocked_reason = None
            template.retry_after = None
            for _ in range(MAX_PER_TEMPLATE):
                if template.next_run > today or processed >= max_occurrences:
                    break
                scheduled = template.next_run
                try:
                    due = scheduled + timedelta(days=template.due_days)
                    next_run = advance_date(scheduled, template.cadence, template.anchor_day)
                except (OverflowError, ValueError):
                    template.blocked_reason = 'date_limit'
                    template.retry_after = now + RETRY_DELAY
                    template.version += 1
                    result.blocked += 1
                    break
                occurrence = Occurrence.query.filter_by(template_id=template.id, scheduled_on=scheduled).first()
                if occurrence is None:
                    task = Todo(title=template.title, description=template.description, priority=template.priority,
                                organization_id=template.organization_id, status='новая', is_completed=False,
                                start_date=scheduled, due_date=due, created_by_id=template.creator_id,
                                created_at=now, updated_at=now)
                    db.session.add(task)
                    db.session.flush()
                    db.session.add(Occurrence(template_id=template.id, organization_id=template.organization_id,
                                              scheduled_on=scheduled, todo_id=task.id,
                                              assignee_id=template.assignee_id, escalation_enabled=template.escalation_enabled,
                                              created_at=now))
                    db.session.flush()
                    result.created += 1
                else:
                    # Even a manually deleted Todo has an occurrence identity.
                    result.skipped_existing += 1
                template.next_run = next_run
                template.version += 1
                processed += 1
        # Existing occurrences remain obligations even if their schedule was
        # disabled. No external message and no duplicate escalation on reopen.
        overdue = (Occurrence.query.join(Todo, Todo.id == Occurrence.todo_id).filter(
            Occurrence.escalation_enabled.is_(True), Occurrence.escalated_at.is_(None),
            Todo.organization_id == Occurrence.organization_id,
            Todo.is_completed.is_not(True), Todo.status != 'выполнена', Todo.due_date < today,
        ).order_by(Todo.due_date, Occurrence.id)
          .limit(max_escalations).with_for_update(of=(Occurrence, Todo), skip_locked=True).all())
        for occurrence in overdue:
            occurrence.escalated_at = now
            result.escalated += 1
        db.session.commit()
        return result
    except Exception:
        db.session.rollback()
        raise
