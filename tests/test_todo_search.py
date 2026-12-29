from datetime import date
from pathlib import Path

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader

from models import Organization, Todo, User, UserRole, db
from templates.auth.session_security import credential_stamp
from templates.roles.database_roles import save_role
from templates.roles.permissions import Permissions as P
from templates.roles.permissions import Role
from templates.todo.todo import bluprint_todo_routes


@pytest.fixture()
def todo_app():
    app = Flask('todo-search-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}),
        app.jinja_loader,
    ])
    app.register_blueprint(bluprint_todo_routes)
    db.init_app(app)

    with app.app_context():
        db.create_all()
        org = Organization(id=1, name='Отдел эксплуатации')
        user = User(id=1, username='operator', password_hash='unused', organization_id=1)
        role = Role(None, 'Todo reader', permissions={P.todo_read})
        db.session.add_all([org, user])
        save_role(role, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=role.id))
        db.session.add_all([
            Todo(title='Заменить маршрутизатор', description='На складе', organization_id=1, due_date=date(2026, 12, 20)),
            Todo(title='Проверить резервное копирование', description='Еженедельная проверка', organization_id=1),
        ])
        db.session.commit()

    client = app.test_client()
    with app.app_context():
        user = db.session.get(User, 1)
        with client.session_transaction() as session:
            session.update(user_id=1, credential_stamp=credential_stamp(user))
    yield app, client
    with app.app_context():
        db.session.remove()
        db.drop_all()


def test_search_filters_title_description_and_organization(todo_app):
    _, client = todo_app

    response = client.get('/todo?q=маршрутизатор')
    assert response.status_code == 200
    assert 'Заменить маршрутизатор' in response.text
    assert 'Проверить резервное копирование' not in response.text

    response = client.get('/todo?q=Еженедельная')
    assert 'Проверить резервное копирование' in response.text
    assert 'Заменить маршрутизатор' not in response.text

    response = client.get('/todo?q=эксплуатации')
    assert 'Заменить маршрутизатор' in response.text
    assert 'Проверить резервное копирование' in response.text


def test_search_keeps_completed_filter_and_empty_state(todo_app):
    _, client = todo_app

    response = client.get('/todo?q=ничего-нет&show_completed=true')
    assert response.status_code == 200
    assert 'Задачи не найдены' in response.text
    assert 'value="ничего-нет"' in response.text
    assert 'name="show_completed" value="true"' in response.text

def grant_task_role(app, *permissions):
    with app.app_context():
        role = Role(None, 'Task manager', permissions=set(permissions))
        save_role(role, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=role.id))
        db.session.commit()


def test_tasks_scope_in_list_forms_actions_stats_and_excel(todo_app):
    from flask import session

    from excel_utils import scoped_export_query

    app, client = todo_app
    with app.app_context():
        db.session.add_all([
            Organization(id=2, name='Другой филиал'),
            Todo(id=10, title='Чужой отчёт', organization_id=2, is_completed=True),
            Todo(id=11, title='Без привязки'),
        ])
        db.session.commit()

    html = client.get('/todo?show_completed=true').text
    assert 'Чужой отчёт' not in html and 'Без привязки' not in html
    assert 'Всего: 2 задач' in html and '/add_todo' not in html
    assert client.post('/complete_todo/1').status_code == 403
    grant_task_role(app, P.todo_manage)
    assert 'Другой филиал' not in client.get('/add_todo').text
    assert client.get('/edit_todo/10').status_code == 404
    for action in ('complete', 'reopen', 'delete', 'edit'):
        assert client.post(f'/{action}_todo/10').status_code == 404
    for path in ('/add_todo', '/edit_todo/1'):
        assert client.post(path, data={'title': 'Перенос', 'organization_id': 2}).status_code == 403
    with app.test_request_context():
        session.update(user_id=1, credential_stamp=credential_stamp(db.session.get(User, 1)))
        _, query = scoped_export_query('todo.todo')
        assert {t.id for t in query.all()} == {1, 2}
    with client.session_transaction() as state:
        state['current_org_id'] = 'all'
    assert client.get('/todo').status_code == 403


def test_task_global_and_selected_organizations(todo_app):
    app, client = todo_app
    grant_task_role(app, P.todo_manage, P.organizations_manage_all)
    with app.app_context():
        db.session.add(Todo(id=10, title='Без привязки'))
        db.session.commit()
    assert client.get('/edit_todo/10').status_code == 404
    with client.session_transaction() as state:
        state['current_org_id'] = 'all'
    assert 'Без привязки' in client.get('/todo').text
    assert client.get('/edit_todo/10').status_code == 200


def test_task_lifecycle_and_overdue_dates(todo_app):
    from datetime import timedelta
    app, client = todo_app
    grant_task_role(app, P.todo_manage)
    due = (date.today() - timedelta(days=1)).isoformat()
    form = {'title': 'Тестовая задача', 'due_date': due, 'status': 'новая', 'priority': 'высокий'}
    assert client.get('/add_todo').status_code == 200
    assert client.post('/add_todo', data=form).status_code == 302
    with app.app_context():
        task = Todo.query.filter_by(title=form['title']).one()
        assert task.organization_id == 1
        tid = task.id
    assert f'value="{due}"' in client.get(f'/edit_todo/{tid}').text
    listing = '/todo?q=Тестовая&show_completed=true'
    assert 'title="Просрочено"' in client.get(listing).text
    for action in ('complete', 'reopen', 'delete'):
        assert client.get(f'/{action}_todo/{tid}').status_code == 405
    assert client.post(f'/complete_todo/{tid}').status_code == 302
    assert 'title="Просрочено"' not in client.get(listing).text
    with app.app_context():
        completed_at = db.session.get(Todo, tid).completed_at
        assert completed_at
    form.update(status='выполнена', description='Готово')
    assert client.post(f'/edit_todo/{tid}', data=form).status_code == 302
    with app.app_context():
        assert db.session.get(Todo, tid).completed_at == completed_at
    assert client.post(f'/reopen_todo/{tid}').status_code == 302
    with app.app_context():
        task = db.session.get(Todo, tid)
        assert not task.is_completed and task.completed_at is None and task.status == 'в работе'
    form.update(status='новая', due_date=date.today().isoformat())
    assert client.post(f'/edit_todo/{tid}', data=form).status_code == 302
    assert 'title="Просрочено"' not in client.get(listing).text
    assert client.post(f'/delete_todo/{tid}').status_code == 302
    with app.app_context():
        assert db.session.get(Todo, tid) is None


def test_comments_respect_task_scope_and_validate_input(todo_app):
    from models import TodoComment

    app, client = todo_app
    with app.app_context():
        db.session.add_all([Organization(id=2, name='Другой филиал'),
                            Todo(id=10, title='Чужая задача', organization_id=2)])
        db.session.commit()
    assert client.post('/todo/10', data={'body': 'Чужой комментарий'}).status_code == 404
    assert client.post('/todo/1', data={'body': '   '}).status_code == 200
    response = client.post('/todo/1', data={'body': '<b>Готово</b>'}, follow_redirects=True)
    assert response.status_code == 200
    assert '&lt;b&gt;Готово&lt;/b&gt;' in response.text
    assert 'operator' in response.text
    with app.app_context():
        assert TodoComment.query.count() == 1
        assert TodoComment.query.one().author_id == 1


def test_task_start_date_is_saved_and_invalid_date_rejected(todo_app):
    app, client = todo_app
    grant_task_role(app, P.todo_read, P.todo_manage)
    response = client.post('/edit_todo/1', data={
        'title': 'Задача', 'status': 'новая', 'priority': 'средний',
        'organization_id': '1', 'start_date': '2026-12-29',
    })
    assert response.status_code == 302
    with app.app_context():
        assert db.session.get(Todo, 1).start_date == date(2026, 12, 29)
    assert '29.12.2026' in client.get('/todo/1').text
    response = client.post('/edit_todo/1', data={
        'title': 'Задача', 'status': 'новая', 'priority': 'средний',
        'organization_id': '1', 'start_date': 'invalid',
    })
    assert response.status_code == 200
    with app.app_context():
        assert db.session.get(Todo, 1).start_date == date(2026, 12, 29)
