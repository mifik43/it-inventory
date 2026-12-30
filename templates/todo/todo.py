import hashlib
import hmac
import json
from datetime import date, datetime, timedelta

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from sqlalchemy import and_, case, func, or_
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from logger import logger
from models import Todo, TodoComment
from templates.base.database_helper import db
from templates.base.list_pagination import PAGE_SIZES, list_page
from templates.base.organization_utils import (
    ALL_ORGANIZATIONS,
    selected_organization_scope,
)
from templates.base.requirements import (
    get_current_user,
    get_current_user_permissions,
    permissions_required,
)
from templates.recurring_tasks.models import RecurringTaskOccurrence
from templates.roles.permissions import Permissions
from templates.sites.scope import sites_for_records
from templates.todo.scope import search_tasks, selected_tasks

bluprint_todo_routes = Blueprint("todo", __name__)

STATUSES = ('новая', 'в работе', 'отложена', 'выполнена')
PRIORITIES = ('низкий', 'средний', 'высокий', 'критичный')
TASK_ACCESS = [Permissions.todo_read, Permissions.todo_manage, Permissions.todo_submit, Permissions.todo_assigned_work]

DEADLINES = {
    'overdue': 'Просрочено',
    'today': 'На сегодня',
    'week': 'Следующие 7 дней',
    'none': 'Без срока',
}


def _deadline_filter(args):
    chosen = args.get('deadline', '')
    if len(args.getlist('deadline')) > 1 or (chosen and chosen not in DEADLINES):
        abort(400, description='Неизвестный фильтр срока задачи.')
    return chosen


def _deadline_predicates(today):
    active = Todo.is_completed.is_not(True)
    return {
        'overdue': and_(active, Todo.due_date < today),
        'today': and_(active, Todo.due_date == today),
        'week': and_(active, Todo.due_date > today, Todo.due_date <= today + timedelta(days=7)),
        'none': and_(active, Todo.due_date.is_(None)),
    }


def _return_to_list():
    # Keep only allowlisted and bounded query controls; never follow a caller-supplied URL.
    args = request.args
    if not any(key in args for key in ('deadline', 'q', 'status', 'priority', 'show_completed', 'per_page', 'page')):
        return url_for('todo.todo')
    status = args.get('status', '').strip()
    priority = args.get('priority', '').strip()
    size = args.get('per_page', 25, type=int)
    return url_for('todo.todo', deadline=_deadline_filter(args), q=args.get('q', '').strip()[:100],
                   status=status if status in STATUSES else '', priority=priority if priority in PRIORITIES else '',
                   show_completed='true' if args.get('show_completed', '').lower() == 'true' else 'false',
                   per_page=size if size in PAGE_SIZES else 25,
                   page=max(1, min(100000, args.get('page', 1, type=int))))


def _detail_list_context(args):
    # List page and comment page are distinct. Carry only the list controls
    # that the task listing understands; never carry a caller-supplied URL.
    keys = ('deadline', 'q', 'status', 'priority', 'show_completed', 'per_page', 'page')
    if not any('list_' + key in args for key in keys):
        return {}
    deadline = args.get('list_deadline', '')
    status = args.get('list_status', '').strip()
    priority = args.get('list_priority', '').strip()
    size = args.get('list_per_page', 25, type=int)
    return {
        'deadline': deadline if deadline in DEADLINES else '',
        'q': args.get('list_q', '').strip()[:100],
        'status': status if status in STATUSES else '',
        'priority': priority if priority in PRIORITIES else '',
        'show_completed': 'true' if args.get('list_show_completed', '').lower() == 'true' else 'false',
        'per_page': size if size in PAGE_SIZES else 25,
        'page': max(1, min(100000, args.get('list_page', 1, type=int))),
    }


def _detail_params(list_context):
    return {'list_' + key: value for key, value in list_context.items()}


def _assigned_query(user_id):
    return RecurringTaskOccurrence.query.filter_by(assignee_id=user_id).join(
        Todo, and_(Todo.id == RecurringTaskOccurrence.todo_id,
                   Todo.organization_id == RecurringTaskOccurrence.organization_id))


def _visible_tasks():
    query = selected_tasks()
    rights = get_current_user_permissions()
    if Permissions.todo_read not in rights and Permissions.todo_manage not in rights:
        actor = get_current_user().id
        predicates = []
        if Permissions.todo_submit in rights:
            predicates.append(Todo.created_by_id == actor)
        if Permissions.todo_assigned_work in rights:
            assigned = _assigned_query(actor).with_entities(RecurringTaskOccurrence.todo_id)
            predicates.append(Todo.id.in_(assigned.statement))
        query = query.filter(or_(*predicates) if predicates else Todo.id.is_(None))
    return query


def _is_assigned(task):
    return (Permissions.todo_assigned_work in get_current_user_permissions() and
            _assigned_query(get_current_user().id).filter(Todo.id == task.id).first() is not None)


def _can_comment(task, assigned=None):
    rights = get_current_user_permissions()
    return (Permissions.todo_manage in rights or
            (Permissions.todo_submit in rights and task.created_by_id == get_current_user().id) or
            (_is_assigned(task) if assigned is None else assigned))


def _status_task(todo_id):
    # Only the administrator or a currently assigned operator with the
    # specific right can change completion status. No broad edit/delete grant.
    query = (selected_tasks() if Permissions.todo_manage in get_current_user_permissions() else _visible_tasks()).filter_by(id=todo_id).with_for_update(of=Todo)
    task = query.first_or_404()
    if Permissions.todo_manage not in get_current_user_permissions() and not _is_assigned(task):
        abort(403)
    return task


@bluprint_todo_routes.route('/todo')
@permissions_required(TASK_ACCESS)
def todo():
    show_completed = request.args.get('show_completed', 'false').lower() == 'true'
    term = request.args.get('q', '').strip()[:100]
    deadline = _deadline_filter(request.args)
    today = date.today()
    deadline_predicates = _deadline_predicates(today)
    query = _visible_tasks()
    if term:
        query = search_tasks(query, term)

    status_filter = request.args.get('status', '').strip()
    priority_filter = request.args.get('priority', '').strip()
    if status_filter not in STATUSES:
        status_filter = ''
    if priority_filter not in PRIORITIES:
        priority_filter = ''
    if status_filter:
        query = query.filter(Todo.status == status_filter)
    if priority_filter:
        query = query.filter(Todo.priority == priority_filter)
    if status_filter == 'выполнена':
        show_completed = True
    # Compute quick-filter counts using the same scoped/search/status/priority query,
    # before the selected deadline narrows it. No count from hidden organizations or peers.
    deadline_counts = dict(zip(DEADLINES, query.with_entities(*[
        func.count(case((predicate, Todo.id))) for predicate in deadline_predicates.values()
    ]).one(), strict=True))
    if deadline:
        query = query.filter(deadline_predicates[deadline])
        show_completed = False
    total, completed, in_progress = query.with_entities(
        func.count(Todo.id),
        func.count(case((Todo.is_completed.is_(True), Todo.id))),
        func.count(case((and_(Todo.status == 'в работе', Todo.is_completed.is_not(True)), Todo.id))),
    ).one()
    if not show_completed:
        query = query.filter(Todo.is_completed.is_not(True))
    pagination = list_page(query.options(joinedload(Todo.organization), joinedload(Todo.creator)).order_by(
        case({'в работе': 1, 'новая': 2, 'отложена': 3}, value=Todo.status, else_=4),
        case({'критичный': 1, 'высокий': 2, 'средний': 3}, value=Todo.priority, else_=4),
        Todo.due_date.asc().nullslast(), Todo.created_at.desc(), Todo.id.desc(),
    ))
    rights = get_current_user_permissions()
    assigned_ids = set()
    if Permissions.todo_assigned_work in rights and pagination.items:
        assigned_ids = {row[0] for row in _assigned_query(get_current_user().id)
                        .filter(Todo.id.in_([task.id for task in pagination.items]))
                        .with_entities(Todo.id).all()}
    comment_ids = [task.id for task in pagination.items if _can_comment(task, task.id in assigned_ids)]
    counts = dict(db.session.query(TodoComment.todo_id, func.count(TodoComment.id))
                  .filter(TodoComment.todo_id.in_(comment_ids)).group_by(TodoComment.todo_id).all()) if comment_ids else {}
    rights = get_current_user_permissions()
    list_params = {'q': term, 'status': status_filter, 'priority': priority_filter, 'deadline': deadline,
                   'show_completed': 'true' if show_completed else 'false', 'per_page': pagination.per_page}
    return render_template(
        'todo/todo.html', todos=pagination.items, total_tasks=pagination.total,
        in_progress=in_progress, pagination=pagination,
        show_completed=show_completed, all_tasks_total=total, all_tasks_completed=completed,
        search_query=term, today=today, status_filter=status_filter, priority_filter=priority_filter,
        deadline_filter=deadline, deadlines=DEADLINES, deadline_counts=deadline_counts, list_params=list_params,
        detail_params=_detail_params(dict(list_params, page=pagination.page)),
        statuses=STATUSES, priorities=PRIORITIES,
        sites_by_record=sites_for_records('todo', pagination.items),
        can_manage=Permissions.todo_manage in rights,
        can_create=Permissions.todo_manage in rights or Permissions.todo_submit in rights,
        comment_counts=counts, assigned_ids=assigned_ids,
        can_status=Permissions.todo_manage in rights or Permissions.todo_assigned_work in rights,
    )


def _set_status(task, status):
    task.status = status
    task.is_completed = status == 'выполнена'
    if task.is_completed:
        task.completed_at = task.completed_at or datetime.now()
    else:
        task.completed_at = None


def _commit(message):
    try:
        db.session.commit()
    except SQLAlchemyError:
        db.session.rollback()
        logger.warning('Ошибка сохранения задачи')
        flash('Не удалось сохранить изменения задачи.', 'error')
        return False
    flash(message, 'success')
    return True


def _task_revision(task):
    # Include the edited state as well as the timestamp: legacy NULL timestamps
    # or equal clock values must not turn a changed record into the same revision.
    values = (task.id, task.organization_id, task.title, task.description, task.status,
              task.priority, task.start_date, task.due_date, task.is_completed,
              task.completed_at, task.created_at, task.updated_at, task.created_by_id)
    return hashlib.sha256(json.dumps(values, default=str, ensure_ascii=False,
                                     separators=(',', ':')).encode('utf-8')).hexdigest()


def task_form(task=None, *, site=None):
    organizations, selected = selected_organization_scope()
    if site is not None:
        selected = site.organization_id
        organizations = [org for org in organizations if org.id == selected]
    can_manage = Permissions.todo_manage in get_current_user_permissions()
    allow_unassigned = selected == ALL_ORGANIZATIONS and can_manage
    if not organizations and not allow_unassigned:
        abort(403, description='Для работы с задачами необходима организация.')

    revision = _task_revision(task) if task is not None else ''

    def render_form(*, conflict=False):
        return render_template(
            'todo/form.html', task=task, site=site, organizations=organizations,
            allow_unassigned=allow_unassigned, statuses=STATUSES, priorities=PRIORITIES,
            can_manage=can_manage, revision=revision, edit_conflict=conflict,
        )

    if request.method == 'POST':
        org_id = request.form.get('organization_id', '').strip()
        if org_id:
            if org_id not in {str(org.id) for org in organizations}:
                abort(403)
            org_id = int(org_id)
        else:
            if allow_unassigned:
                org_id = None
            elif selected not in (ALL_ORGANIZATIONS, None):
                org_id = int(selected)
            else:
                abort(400, description='Выберите организацию.')

        title = request.form.get('title', '').strip()
        status = request.form.get('status', 'новая') if can_manage else 'новая'
        priority = request.form.get('priority', 'средний')
        due = request.form.get('due_date', '').strip()
        start = request.form.get('start_date', task.start_date.isoformat() if task and task.start_date else '').strip()
        if not can_manage and org_id is None:
            abort(403)
        if task is not None:
            # The edit route already acquired the scoped row lock. Compare the
            # sent revision under that lock before changing any task fields.
            submitted = request.form.get('revision', '')
            valid = (len(request.form.getlist('revision')) == 1 and len(submitted) == 64
                     and all(char in '0123456789abcdef' for char in submitted))
            if not valid or not hmac.compare_digest(submitted, revision):
                # Never give a stale form a fresh revision: even a forged
                # re-submit of that form must not silently overwrite data.
                revision = submitted if valid else ''
                return render_form(conflict=True), 409
        if (task is not None and task.organization_id != org_id
                and RecurringTaskOccurrence.query.filter_by(todo_id=task.id).first()):
            abort(400, description='Нельзя перенести повторяющуюся задачу в другую организацию.')
        if task is not None and task.organization_id != org_id and db.session.query(TodoComment.id).filter_by(todo_id=task.id).first():
            abort(400, description='Нельзя перенести задачу с перепиской в другую организацию.')

        if status not in STATUSES or priority not in PRIORITIES:
            abort(400, description='Проверьте статус и приоритет задачи.')
        try:
            due_date = datetime.strptime(due, '%Y-%m-%d').date() if due else None
            start_date = datetime.strptime(start, '%Y-%m-%d').date() if start else None
            if start_date and due_date and start_date > due_date:
                raise ValueError('start after due')
        except ValueError:
            flash('Проверьте даты: начало задачи не может быть позже срока выполнения.', 'error')
        else:
            if not title or len(title) > 200:
                flash('Введите название задачи длиной от 1 до 200 символов.', 'error')
            else:
                record = task if task is not None else Todo()
                record.organization_id = org_id
                record.title = title
                record.description = request.form.get('description', '')
                record.priority = priority
                record.due_date = due_date
                record.start_date = start_date
                if task is None:
                    record.created_by_id = get_current_user().id
                _set_status(record, status)
                db.session.add(record)
                if site is not None:
                    site.tasks.append(record)
                if _commit('Задача сохранена.'):
                    if site is not None:
                        return redirect(url_for('sites.detail', site_id=site.id, _anchor='todo'))
                    return redirect(url_for('todo.todo') if can_manage else url_for('todo.detail', todo_id=record.id))

    return render_form()


@bluprint_todo_routes.route('/add_todo', methods=['GET', 'POST'])
@permissions_required([Permissions.todo_manage, Permissions.todo_submit])
def add_todo():
    return task_form()


@bluprint_todo_routes.route('/edit_todo/<int:todo_id>', methods=['GET', 'POST'])
@permissions_required(Permissions.todo_manage)
def edit_todo(todo_id):
    query = selected_tasks().filter_by(id=todo_id)
    if request.method == 'POST':
        query = query.with_for_update(of=Todo)
    return task_form(query.first_or_404())


@bluprint_todo_routes.post('/delete_todo/<int:todo_id>')
@permissions_required(Permissions.todo_manage)
def delete_todo(todo_id):
    return_url = _return_to_list()
    task = selected_tasks().filter_by(id=todo_id).first_or_404()
    db.session.delete(task)
    _commit('Задача удалена.')
    return redirect(return_url)


@bluprint_todo_routes.post('/complete_todo/<int:todo_id>')
@permissions_required([Permissions.todo_manage, Permissions.todo_assigned_work])
def complete_todo(todo_id):
    return_url = _return_to_list()
    task = _status_task(todo_id)
    _set_status(task, 'выполнена')
    _commit('Задача выполнена.')
    return redirect(return_url)


@bluprint_todo_routes.post('/reopen_todo/<int:todo_id>')
@permissions_required([Permissions.todo_manage, Permissions.todo_assigned_work])
def reopen_todo(todo_id):
    return_url = _return_to_list()
    task = _status_task(todo_id)
    _set_status(task, 'в работе')
    _commit('Задача возвращена в работу.')
    return redirect(return_url)


@bluprint_todo_routes.route('/toggle_completed')
@permissions_required(TASK_ACCESS)
def toggle_completed():
    return redirect(url_for('todo.todo', show_completed=request.args.get('show_completed', 'false')))

@bluprint_todo_routes.route('/todo/<int:todo_id>', methods=['GET', 'POST'])
@permissions_required(TASK_ACCESS)
def detail(todo_id):
    query = _visible_tasks().filter_by(id=todo_id)
    if request.method == 'POST':
        # Serialize comments against an organization change of the parent task.
        query = query.with_for_update(of=Todo)
    else:
        query = query.options(joinedload(Todo.creator), joinedload(Todo.organization)).with_for_update(read=True, of=Todo)
    task = query.first_or_404()
    can_comment = _can_comment(task)
    list_context = _detail_list_context(request.args)
    detail_params = _detail_params(list_context)
    if request.method == 'POST':
        # No writes from a read-only role, nor from a different task author.
        if not can_comment:
            abort(403)
        body = request.form.get('body', '').strip()
        if not body or len(body) > 5000:
            flash('Введите комментарий длиной от 1 до 5000 символов.', 'error')
        else:
            db.session.add(TodoComment(todo_id=task.id, author_id=get_current_user().id, body=body))
            if _commit('Комментарий добавлен.'):
                return redirect(url_for('todo.detail', todo_id=task.id, _anchor='comments', **detail_params))
    comments = list_page(TodoComment.query.filter_by(todo_id=task.id)
                         .options(joinedload(TodoComment.author))
                         .order_by(TodoComment.created_at.desc(), TodoComment.id.desc())) if can_comment else None
    occurrence = RecurringTaskOccurrence.query.filter_by(todo_id=task.id, organization_id=task.organization_id).first()
    responsible = occurrence.assignee.display_name if occurrence and occurrence.assignee and occurrence.assignee.organization_id == task.organization_id else None
    return render_template('todo/detail.html', task=task, comments=comments, can_comment=can_comment, responsible=responsible,
                           list_context=list_context, detail_params=detail_params,
                           can_status=Permissions.todo_manage in get_current_user_permissions() or _is_assigned(task),
                           can_manage=Permissions.todo_manage in get_current_user_permissions())
