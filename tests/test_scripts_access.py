from pathlib import Path
from unittest.mock import Mock

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader

from models import Organization, Script, ScriptResult, User, UserRole, db
from templates.auth.session_security import credential_stamp, enforce_browser_security
from templates.base.navigation import create_scripts_link
from templates.roles.database_roles import save_role
from templates.roles.permissions import Permissions as P
from templates.roles.permissions import Role
from templates.scripts import script as scripts


@pytest.fixture()
def scripts_app(monkeypatch):
    app = Flask('scripts-access-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', PUBLIC_ORIGIN='http://localhost',
                      SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}),
        app.jinja_loader,
    ])
    app.before_request(enforce_browser_security)
    app.register_blueprint(scripts.bluprint_script_routes)
    db.init_app(app)

    # Never execute even a test script: exercise the route with a stub.
    executor = Mock(return_value={
        'success': True, 'output': 'test output', 'error': '',
        'return_code': 0, 'execution_time': 0.1,
    })
    monkeypatch.setattr('script_utils.execute_script', executor)
    with app.app_context():
        db.create_all()
        db.session.add(Organization(id=1, name='Test'))
        for user_id in (1, 2, 3):
            db.session.add(User(id=user_id, username=f'user-{user_id}',
                                password_hash='unused', organization_id=1))
        db.session.flush()
        for user_id, permission in ((2, P.scripts_read), (3, P.scripts_manage)):
            role = Role(None, f'script-role-{user_id}', permissions={permission})
            save_role(role, db=db.session)
            db.session.add(UserRole(user_id=user_id, role_id=role.id))
        db.session.add(Script(id=1, name='Test script', filename='test.bat',
                              content='test placeholder', organization_id=1))
        db.session.commit()

    yield app, executor
    with app.app_context():
        db.session.remove()
        db.drop_all()


def login(app, user_id):
    client = app.test_client()
    if user_id is not None:
        with app.app_context():
            user = db.session.get(User, user_id)
            stamp = credential_stamp(user)
        with client.session_transaction() as browser_session:
            browser_session.update(user_id=user_id, credential_stamp=stamp)
            from auth_fixture import fixture_login
            fixture_login(client, browser_session)
    return client


@pytest.mark.parametrize('user_id', [None, 1])
def test_scripts_require_permission_for_every_route(scripts_app, user_id):
    app, executor = scripts_app
    client = login(app, user_id)
    for path in ('/scripts', '/view_script/1', '/view_script_results/1',
                 '/download_script/1', '/add_script', '/edit_script/1'):
        assert client.get(path).status_code == 403
    for path in ('/add_script', '/edit_script/1', '/run_script/1', '/delete_script/1'):
        assert client.post(path, headers={'Origin': 'http://localhost'}).status_code == 403
    executor.assert_not_called()
    with app.app_context():
        assert db.session.get(Script, 1) is not None
        assert ScriptResult.query.count() == 0


def test_read_only_user_can_view_but_not_manage_scripts(scripts_app):
    app, executor = scripts_app
    client = login(app, 2)
    for path in ('/scripts', '/view_script/1', '/view_script_results/1', '/download_script/1'):
        assert client.get(path).status_code == 200
    assert b'test placeholder' in client.get('/download_script/1').data
    for path in ('/scripts', '/view_script/1', '/view_script_results/1'):
        content = client.get(path).text
        assert 'action="/run_script/1"' not in content
        assert 'action="/delete_script/1"' not in content
        assert 'href="/edit_script/1"' not in content
        assert 'href="/add_script"' not in content
    for path in ('/add_script', '/edit_script/1'):
        assert client.get(path).status_code == 403
    for path in ('/add_script', '/edit_script/1', '/run_script/1', '/delete_script/1'):
        assert client.post(path, headers={'Origin': 'http://localhost'}).status_code == 403
    executor.assert_not_called()


def test_manager_actions_require_post_and_browser_security(scripts_app):
    app, executor = scripts_app
    client = login(app, 3)
    response = client.get('/scripts')
    assert response.status_code == 200
    assert 'action="/run_script/1"' not in response.text
    assert 'action="/delete_script/1"' in response.text
    assert client.get('/run_script/1').status_code == 405
    assert client.get('/delete_script/1').status_code == 405
    assert client.get('/add_script').status_code == 200
    assert client.get('/edit_script/1').status_code == 200
    with client.session_transaction() as browser_session:
        token = browser_session['browser_csrf_token']

    assert client.post('/run_script/1').status_code == 403
    assert client.post('/run_script/1', data={'csrf_token': token},
                       headers={'Origin': 'http://other.example'}).status_code == 403
    executor.assert_not_called()
    assert client.post('/run_script/1', data={'csrf_token': token}).status_code == 403
    executor.assert_not_called()
    with app.app_context():
        assert ScriptResult.query.count() == 0
        assert db.session.get(Script, 1) is not None

    assert client.post('/delete_script/1', headers={'Origin': 'http://localhost'}).status_code == 302
    with app.app_context():
        assert db.session.get(Script, 1) is None
        assert ScriptResult.query.count() == 0


def test_scripts_menu_declares_existing_permissions():
    assert set(create_scripts_link().permissions) == {P.scripts_read, P.scripts_manage}


def test_manager_can_add_and_edit_scripts(scripts_app):
    app, executor = scripts_app
    client = login(app, 3)
    form = {'name': 'New test script', 'filename': 'new.bat', 'content': 'new placeholder'}
    headers = {'Origin': 'http://localhost'}
    assert client.post('/add_script', data=form, headers=headers).status_code == 302
    assert client.post('/edit_script/1', data=form, headers=headers).status_code == 302
    with app.app_context():
        assert Script.query.count() == 2
        script = db.session.get(Script, 1)
        assert script.name == 'New test script'
        assert script.content == 'new placeholder'
    executor.assert_not_called()
