from datetime import date
from pathlib import Path

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader

from models import Organization, Todo, User, UserRole, db
from templates.auth.session_security import credential_stamp
from templates.roles.database_roles import save_role
from templates.roles.permissions import Permissions as P, Role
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