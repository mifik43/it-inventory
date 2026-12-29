from datetime import date, datetime

from flask import Blueprint, abort, flash, redirect, render_template, request, url_for
from sqlalchemy import case
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload

from logger import logger
from models import Todo, TodoComment
from templates.base.database_helper import db
from templates.base.organization_utils import ALL_ORGANIZATIONS, selected_organization_scope
from templates.base.requirements import get_current_user, get_current_user_permissions, permissions_required
from templates.roles.permissions import Permissions
from templates.sites.scope import sites_for_records
from templates.todo.scope import search_tasks, selected_tasks

bluprint_todo_routes = Blueprint("todo", __name__)

STATUSES = ('новая', 'в работе', 'отложена', 'выполнена')
PRIORITIES = ('низкий', 'средний', 'высокий', 'критичный')


@bluprint_todo_routes.route('/todo')
@permissions_required(Permissions.todo_read)
def todo():
    show_completed = request.args.get('show_completed', 'false').lower() == 'true'
    term = request.args.get('q', '').strip()[:100]
    query = selected_tasks()
    if term:
        query = search_tasks(query, term)

    completed = query.filter(Todo.is_completed.is_(True)).count()
    if not show_completed:
        query = query.filter(Todo.is_completed.is_not(True))
    tasks = query.options(joinedload(Todo.organization)).order_by(
        case({'в работе': 1, 'новая': 2, 'отложена': 3}, value=Todo.status, else_=4),
        case({'критичный': 1, 'высокий': 2, 'средний': 3}, value=Todo.priority, else_=4),
        Todo.due_date.asc().nullslast(), Todo.created_at.desc(),
    ).all()
    total = len(tasks) if show_completed else len(tasks) + completed
    return render_template(
        'todo/todo.html', todos=tasks, total_tasks=len(tasks),
        in_progress=sum(t.status == 'в работе' and not t.is_completed for t in tasks),
        show_completed=show_completed, all_tasks_total=total, all_tasks_completed=completed,
        search_query=term, today=date.today(),
        sites_by_record=sites_for_records('todo', tasks),
        can_manage=Permissions.todo_manage in get_current_user_permissions(),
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
        logger.exception('Ошибка сохранения задачи')
        flash('Не удалось сохранить изменения задачи.', 'error')
        return False
    flash(message, 'success')
    return True


def task_form(task=None, *, site=None):
    organizations, selected = selected_organization_scope()
    if site is not None:
        selected = site.organization_id
        organizations = [org for org in organizations if org.id == selected]
    allow_unassigned = selected == ALL_ORGANIZATIONS
    if not organizations and not allow_unassigned:
        abort(403, description='Для работы с задачами необходима организация.')

    if request.method == 'POST':
        org_id = request.form.get('organization_id', '').strip()
        if org_id:
            if org_id not in {str(org.id) for org in organizations}:
                abort(403)
            org_id = int(org_id)
        else:
            org_id = None if allow_unassigned else int(selected)

        title = request.form.get('title', '').strip()
        status = request.form.get('status', 'новая')
        priority = request.form.get('priority', 'средний')
        due = request.form.get('due_date', '').strip()
        start = request.form.get('start_date', '').strip()
        if status not in STATUSES or priority not in PRIORITIES:
            abort(400, description='Проверьте статус и приоритет задачи.')
        try:
            due_date = datetime.strptime(due, '%Y-%m-%d').date() if due else None
            start_date = datetime.strptime(start, '%Y-%m-%d').date() if start else None
        except ValueError:
            flash('Неверный формат даты.', 'error')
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
                _set_status(record, status)
                db.session.add(record)
                if site is not None:
                    site.tasks.append(record)
                if _commit('Задача сохранена.'):
                    if site is not None:
                        return redirect(url_for('sites.detail', site_id=site.id, _anchor='todo'))
                    return redirect(url_for('todo.todo'))

    return render_template(
        'todo/form.html', task=task, site=site, organizations=organizations,
        allow_unassigned=allow_unassigned, statuses=STATUSES, priorities=PRIORITIES,
    )


@bluprint_todo_routes.route('/add_todo', methods=['GET', 'POST'])
@permissions_required(Permissions.todo_manage)
def add_todo():
    return task_form()


@bluprint_todo_routes.route('/edit_todo/<int:todo_id>', methods=['GET', 'POST'])
@permissions_required(Permissions.todo_manage)
def edit_todo(todo_id):
    return task_form(selected_tasks().filter_by(id=todo_id).first_or_404())


@bluprint_todo_routes.post('/delete_todo/<int:todo_id>')
@permissions_required(Permissions.todo_manage)
def delete_todo(todo_id):
    task = selected_tasks().filter_by(id=todo_id).first_or_404()
    db.session.delete(task)
    _commit('Задача удалена.')
    return redirect(url_for('todo.todo'))


@bluprint_todo_routes.post('/complete_todo/<int:todo_id>')
@permissions_required(Permissions.todo_manage)
def complete_todo(todo_id):
    task = selected_tasks().filter_by(id=todo_id).first_or_404()
    _set_status(task, 'выполнена')
    _commit('Задача выполнена.')
    return redirect(url_for('todo.todo'))


@bluprint_todo_routes.post('/reopen_todo/<int:todo_id>')
@permissions_required(Permissions.todo_manage)
def reopen_todo(todo_id):
    task = selected_tasks().filter_by(id=todo_id).first_or_404()
    _set_status(task, 'в работе')
    _commit('Задача возвращена в работу.')
    return redirect(url_for('todo.todo'))


@bluprint_todo_routes.route('/toggle_completed')
@permissions_required(Permissions.todo_read)
def toggle_completed():
    return redirect(url_for('todo.todo', show_completed=request.args.get('show_completed', 'false')))


@bluprint_todo_routes.route('/todo/<int:todo_id>', methods=['GET', 'POST'])
@permissions_required(Permissions.todo_read)
def detail(todo_id):
    task = selected_tasks().filter_by(id=todo_id).first_or_404()
    if request.method == 'POST':
        body = request.form.get('body', '').strip()
        if not body or len(body) > 5000:
            flash('Введите комментарий длиной от 1 до 5000 символов.', 'error')
        else:
            db.session.add(TodoComment(task=task, author=get_current_user(), body=body))
            if _commit('Комментарий добавлен.'):
                return redirect(url_for('todo.detail', todo_id=task.id))
    return render_template('todo/detail.html', task=task,
                           can_manage=Permissions.todo_manage in get_current_user_permissions())
