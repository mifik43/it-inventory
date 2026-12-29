import re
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

def edit_revision(client, todo_id):
    response = client.get(f'/edit_todo/{todo_id}')
    assert response.status_code == 200
    match = re.search(r'name="revision" value="([0-9a-f]{64})"', response.text)
    assert match
    return match.group(1)


def edit_form(client, todo_id, data):
    return client.post(f'/edit_todo/{todo_id}', data={**data, 'revision': edit_revision(client, todo_id)})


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
    assert edit_form(client, tid, form).status_code == 302
    with app.app_context():
        assert db.session.get(Todo, tid).completed_at == completed_at
    assert client.post(f'/reopen_todo/{tid}').status_code == 302
    with app.app_context():
        task = db.session.get(Todo, tid)
        assert not task.is_completed and task.completed_at is None and task.status == 'в работе'
    form.update(status='новая', due_date=date.today().isoformat())
    assert edit_form(client, tid, form).status_code == 302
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
    assert edit_form(client, 1, form).status_code == 302
    assert '29.12.2026' in client.get('/todo/1').text
    assert '29.12.2026' in client.get('/todo').text
    for invalid in ('invalid', '2027-01-02'):
        assert edit_form(client, 1, dict(form, start_date=invalid)).status_code == 200
        with app.app_context():
            assert db.session.get(Todo, 1).start_date == date(2026, 12, 29)
    assert edit_form(client, 1, dict(form, start_date='')).status_code == 302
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
    response = edit_form(client, 1, {'title': 'Перенос', 'organization_id': '2'})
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


def test_deadline_filters_visible_active_tasks(todo_app):
    from datetime import timedelta

    app, client = todo_app
    today = date.today()
    with app.app_context():
        Todo.query.delete()
        db.session.add(Organization(id=2, name='Другой филиал'))
        db.session.add_all([
            Todo(title='Срок просрочен A', organization_id=1, due_date=today - timedelta(days=1)),
            Todo(title='Срок сегодня B', organization_id=1, due_date=today),
            Todo(title='Срок неделя C', organization_id=1, due_date=today + timedelta(days=7)),
            Todo(title='Срок позже D', organization_id=1, due_date=today + timedelta(days=8)),
            Todo(title='Срок отсутствует E', organization_id=1),
            Todo(title='Срок выполнен F', organization_id=1, due_date=today - timedelta(days=2),
                 status='выполнена', is_completed=True),
            Todo(title='Срок чужой G', organization_id=2, due_date=today - timedelta(days=1)),
        ])
        db.session.commit()
    for chosen, expected in (('overdue', 'A'), ('today', 'B'), ('week', 'C'), ('none', 'E')):
        response = client.get('/todo?deadline=' + chosen + '&show_completed=true')
        assert response.status_code == 200
        assert 'name="deadline"' in response.text
        for key in ('overdue', 'today', 'week', 'none'):
            assert f'data-deadline-count="{key}">1</span>' in response.text
        titles = {'A': 'Срок просрочен A', 'B': 'Срок сегодня B', 'C': 'Срок неделя C',
                  'D': 'Срок позже D', 'E': 'Срок отсутствует E', 'F': 'Срок выполнен F',
                  'G': 'Срок чужой G'}
        assert titles[expected] in response.text
        assert all(title not in response.text for key, title in titles.items() if key != expected)
    assert 'Срок выполнен F' in client.get('/todo?show_completed=true').text
    assert client.get('/todo?deadline=bad').status_code == 400
    assert client.get('/todo?deadline=today&deadline=overdue').status_code == 400


def test_deadline_counts_follow_submitter_scope_and_search(todo_app):
    from datetime import timedelta

    app, _ = todo_app
    due = date.today() - timedelta(days=1)
    with app.app_context():
        role = Role(None, 'Scoped task author', permissions={P.todo_submit})
        save_role(role, db=db.session)
        for uid in (2, 3):
            db.session.add(User(id=uid, username=f'author{uid}', password_hash='unused', organization_id=1))
            db.session.add(UserRole(user_id=uid, role_id=role.id))
        db.session.add_all([
            Todo(title='Мой срочный объект', due_date=due, organization_id=1, created_by_id=2),
            Todo(title='Другой срочный объект', due_date=due, organization_id=1, created_by_id=3),
            Todo(title='Мой обычный объект', organization_id=1, created_by_id=2),
        ])
        db.session.commit()
    author = login_todo_user(app, 2)
    result = author.get('/todo?deadline=overdue&q=срочный')
    assert result.status_code == 200 and 'Мой срочный объект' in result.text
    assert 'Другой срочный объект' not in result.text
    assert 'data-deadline-count="overdue">1</span>' in result.text
    assert 'data-deadline-count="none">0</span>' in result.text
    assert author.post('/complete_todo/1?deadline=overdue').status_code == 403


def test_deadline_pagination_and_action_preserve_internal_return(todo_app):
    from datetime import timedelta
    from urllib.parse import parse_qs, urlsplit

    app, client = todo_app
    grant_task_role(app, P.todo_manage)
    due = date.today() - timedelta(days=1)
    with app.app_context():
        Todo.query.delete()
        db.session.add_all(Todo(id=100+i, title=f'Очередь срока {i}', organization_id=1, due_date=due)
                           for i in range(26))
        db.session.commit()
    path = '/todo?deadline=overdue&q=Очередь&per_page=25'
    first = client.get(path)
    assert 'deadline=overdue' in first.text and 'page=2' in first.text
    second = client.get(path + '&page=2')
    assert second.status_code == 200 and 'Страница 2 из 2' in second.text
    assert 'data-deadline-count="overdue">26</span>' in second.text
    result = client.post('/complete_todo/100?deadline=bad')
    assert result.status_code == 400
    result = client.post('/complete_todo/100?deadline=overdue', headers={'Origin': 'https://other.invalid'})
    assert result.status_code == 403
    result = client.post('/complete_todo/100?deadline=overdue&q=Очередь&per_page=25&page=2&next=https://other.invalid')
    assert result.status_code == 302
    parts = urlsplit(result.location)
    assert parts.path == '/todo' and not parts.netloc and 'next' not in parse_qs(parts.query)
    assert parse_qs(parts.query)['deadline'] == ['overdue']
    after = client.get(result.location)
    assert 'Страница 1 из 1' in after.text and 'data-deadline-count="overdue">25</span>' in after.text
    assert 'Очередь срока 0<' not in after.text


def test_stale_task_edit_cannot_overwrite_completed_or_newer_input(todo_app):
    app, first = todo_app
    grant_task_role(app, P.todo_manage)
    second = login_todo_user(app, 1)
    path = '/edit_todo/1'

    old_first = edit_revision(first, 1)
    old_second = edit_revision(second, 1)
    assert old_first == old_second
    fresh = {'title': 'Актуальная задача', 'description': 'Уже выполнена', 'organization_id': '1',
             'status': 'выполнена', 'priority': 'высокий', 'revision': old_first}
    assert first.post(path, data=fresh).status_code == 302
    draft = {'title': 'Черновик второго окна', 'description': '<script>не потерять</script>', 'organization_id': '1',
             'status': 'новая', 'priority': 'низкий', 'due_date': '2027-01-03', 'revision': old_second}
    response = second.post(path, data=draft)
    assert response.status_code == 409
    assert 'Черновик второго окна' in response.text and '&lt;script&gt;не потерять&lt;/script&gt;' in response.text
    assert 'Актуальная версия' in response.text and 'Задача была изменена' in response.text
    assert f'name="revision" value="{old_second}"' in response.text
    assert 'type="submit" class="btn btn-primary" disabled' in response.text
    with app.app_context():
        task = db.session.get(Todo, 1)
        assert task.title == fresh['title'] and task.description == fresh['description']
        assert task.is_completed and task.status == 'выполнена' and task.completed_at
    assert second.post(path, data=draft).status_code == 409
    assert second.post(path, data={**draft, 'revision': ''}).status_code == 409
    assert second.post(path, data=draft, headers={'Origin': 'https://other.invalid'}).status_code == 403
    current = edit_revision(second, 1)
    assert current != old_second
    assert second.post(path, data={**draft, 'revision': current}).status_code == 302
    with app.app_context():
        task = db.session.get(Todo, 1)
        assert task.title == draft['title'] and task.description == draft['description']
        assert task.status == 'новая' and not task.is_completed and task.completed_at is None
