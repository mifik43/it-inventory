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
    from templates.auth.session_security import (
        browser_csrf_token,
        enforce_browser_security,
    )
    app.before_request(enforce_browser_security)
    app.jinja_env.globals['browser_action_csrf'] = browser_csrf_token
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
    client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
    with app.app_context():
        user = db.session.get(User, 1)
        with client.session_transaction() as session:
            session.update(user_id=1, credential_stamp=credential_stamp(user))
            from auth_fixture import fixture_login
            fixture_login(client, session)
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
        from templates.auth.login_sessions import issue_session
        issue_session(session["user_id"], session)
        db.session.commit()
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

def login_todo_user(app, user_id):
    from auth_fixture import fixture_login
    client = app.test_client()
    client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
    with app.app_context():
        user = db.session.get(User, user_id)
        with client.session_transaction() as state:
            state.update(user_id=user_id, credential_stamp=credential_stamp(user))
            fixture_login(client, state)
    return client


def test_task_submitter_admin_and_readonly_comment_isolation(todo_app):
    from models import TodoComment
    app, reader = todo_app
    with app.app_context():
        db.session.add(Organization(id=2, name='Другой филиал'))
        db.session.add_all([
            User(id=2, username='creator', password_hash='unused', organization_id=1),
            User(id=3, username='peer', password_hash='unused', organization_id=1),
            User(id=4, username='admin-todo', password_hash='unused', organization_id=1),
            User(id=5, username='other-admin', password_hash='unused', organization_id=2),
        ])
        submitter = Role(None, 'Task submitter', permissions={P.todo_submit})
        manager = Role(None, 'Task administrator', permissions={P.todo_read, P.todo_manage})
        save_role(submitter, db=db.session)
        save_role(manager, db=db.session)
        db.session.add_all([UserRole(user_id=uid, role_id=submitter.id) for uid in (2, 3)])
        db.session.add_all([UserRole(user_id=uid, role_id=manager.id) for uid in (4, 5)])
        db.session.add(Todo(id=10, title='Чужой филиал', organization_id=2))
        db.session.commit()
    creator = login_todo_user(app, 2)
    peer = login_todo_user(app, 3)
    admin = login_todo_user(app, 4)
    other_admin = login_todo_user(app, 5)
    assert 'Заменить маршрутизатор' not in creator.get('/todo').text
    assert creator.get('/todo/1').status_code == 404
    assert creator.post('/add_todo', data={'title': 'Запрос автора', 'organization_id': '2'}).status_code == 403
    response = creator.post('/add_todo', data={'title': 'Запрос автора', 'start_date': '2026-12-29',
                                              'due_date': '2027-01-02', 'status': 'выполнена',
                                              'created_by_id': 3})
    assert response.status_code == 302
    with app.app_context():
        task = Todo.query.filter_by(title='Запрос автора').one()
        tid = task.id
        assert task.created_by_id == 2 and task.organization_id == 1
        assert task.status == 'новая' and not task.is_completed
        assert task.start_date == date(2026, 12, 29)
    path = f'/todo/{tid}'
    assert path in creator.get('/todo').text
    assert '29.12.2026' in creator.get(path).text
    assert 'Запрос автора' not in peer.get('/todo').text
    assert peer.get(path).status_code == peer.post(path, data={'body': 'нет'}).status_code == 404
    with app.app_context():
        viewer = Role(None, 'Peer with list visibility', permissions={P.todo_read})
        save_role(viewer, db=db.session)
        db.session.add(UserRole(user_id=3, role_id=viewer.id))
        db.session.commit()
    assert peer.get(path).status_code == 200 and 'Добавить комментарий' not in peer.get(path).text
    assert peer.post(path, data={'body': 'чужая переписка'}).status_code == 403
    assert other_admin.get(path).status_code == other_admin.post(path, data={'body': 'нет'}).status_code == 404
    assert reader.get(path).status_code == 200 and 'Добавить комментарий' not in reader.get(path).text
    assert reader.post(path, data={'body': 'наблюдатель'}).status_code == 403
    assert creator.get(f'/edit_todo/{tid}').status_code == 403
    assert creator.post(f'/complete_todo/{tid}').status_code == 403
    assert creator.post(path, data={'body': ' '}).status_code == 200
    assert creator.post(path, data={'body': 'x' * 5001}).status_code == 200
    assert creator.post(path, data={'body': 'x' * 70000}).status_code == 413
    assert creator.post(path, data={'body': 'csrf'}, headers={'Origin': 'https://other.invalid'}).status_code == 403
    assert creator.post(path, data={'body': '<b>Подробности</b>', 'author_id': 4}).status_code == 302
    response = admin.post(path, data={'body': 'Принято в работу'}, follow_redirects=True)
    assert response.status_code == 200 and 'Принято в работу' in response.text
    assert '&lt;b&gt;Подробности&lt;/b&gt;' in response.text and '<b>Подробности</b>' not in response.text
    assert 'creator' in response.text and 'admin-todo' in response.text
    assert 'Принято в работу' in creator.get(path).text
    assert 'Принято в работу' not in reader.get(path).text
    with app.app_context():
        comments = TodoComment.query.order_by(TodoComment.id).all()
        assert [(c.todo_id, c.author_id) for c in comments] == [(tid, 2), (tid, 4)]
    assert admin.post(f'/delete_todo/{tid}').status_code == 302
    with app.app_context():
        assert db.session.get(Todo, tid) is None
        assert TodoComment.query.count() == 0


def test_start_date_validation_and_existing_tasks(todo_app):
    app, client = todo_app
    grant_task_role(app, P.todo_manage)
    assert 'Начало задачи' in client.get('/add_todo').text
    form = {'title': 'Начало', 'organization_id': '1', 'status': 'новая',
            'start_date': '2026-12-29', 'due_date': '2027-01-01'}
    assert client.post('/edit_todo/1', data=form).status_code == 302
    assert '29.12.2026' in client.get('/todo/1').text
    assert '29.12.2026' in client.get('/todo').text
    for invalid in ('invalid', '2027-01-02'):
        assert client.post('/edit_todo/1', data=dict(form, start_date=invalid)).status_code == 200
        with app.app_context():
            assert db.session.get(Todo, 1).start_date == date(2026, 12, 29)
    assert client.post('/edit_todo/1', data=dict(form, start_date='')).status_code == 302
    with app.app_context():
        assert db.session.get(Todo, 1).start_date is None
        assert db.session.get(Todo, 1).created_by_id is None  # never invent the legacy author
        assert db.session.get(Todo, 2).start_date is None


def test_comments_cannot_move_across_organizations(todo_app):
    app, client = todo_app
    grant_task_role(app, P.todo_manage, P.organizations_manage_all)
    with app.app_context():
        db.session.add(Organization(id=2, name='Другой филиал'))
        db.session.commit()
    assert client.post('/todo/1', data={'body': 'Служебное обсуждение'}).status_code == 302
    with client.session_transaction() as state:
        state['current_org_id'] = 'all'
    response = client.post('/edit_todo/1', data={'title': 'Перенос', 'organization_id': '2'})
    assert response.status_code == 400
    with app.app_context():
        assert db.session.get(Todo, 1).organization_id == 1

def test_comment_history_is_paginated_and_not_exposed_in_readonly_view(todo_app):
    from models import TodoComment
    app, client = todo_app
    grant_task_role(app, P.todo_manage)
    with app.app_context():
        db.session.add_all([TodoComment(todo_id=1, author_id=1, body=f'Comment fixture {i:02}') for i in range(31)])
        db.session.commit()
    first = client.get('/todo/1').text
    second = client.get('/todo/1?page=2').text
    assert 'Comment fixture 30' in first and 'Comment fixture 00' not in first
    assert 'Comment fixture 00' in second and 'Comment fixture 30' not in second
    assert 'Комментарии: 26–31 из 31' in second
