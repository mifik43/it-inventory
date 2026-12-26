from pathlib import Path
import string

from flask import Flask
import pytest
from werkzeug.security import check_password_hash

from models import Role, User, UserRole
from templates.auth.users import bluprint_user_routes
from templates.chat import chat_models  # noqa: F401 - include session subscription metadata
from templates.help.help_routes import bluprint_help_routes
from templates.base.database_helper import db, init_db
from templates.base.navigation import create_main_menu
from templates.base.settings_utils import set_setting
from templates.password_manager.crypto import generate_password
from templates.search.routes import search_bp


@pytest.fixture()
def accounts():
    app = Flask('accounts', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://')
    db.init_app(app)
    app.register_blueprint(bluprint_user_routes)
    app.register_blueprint(search_bp)
    app.add_url_rule('/', 'index', lambda: '')
    app.register_blueprint(bluprint_help_routes)
    app.context_processor(lambda: {'menu': create_main_menu()})
    init_db(app)
    return app, app.test_client()


def test_registration(accounts):
    from templates.auth.policy import valid_password

    app, client = accounts
    assert not valid_password('1234567')
    assert valid_password('12345678')
    assert valid_password('12345678' + 'x' * 120)
    assert not valid_password('12345678' + 'x' * 121)
    assert client.get('/users/register').status_code == 302
    with app.app_context():
        set_setting('registration_enabled', 'true')
        set_setting('default_role_on_register', 'admin')  # Ignore unsafe legacy configuration.
    assert 'Создание аккаунта' in client.get('/users/register').text
    data = {'username': 'новый', 'last_name': 'Новый', 'first_name': 'Пользователь', 'password': 'short'}
    assert '8 до 128' in client.post('/users/register', data=data).text
    data['password'] = '1234567'
    assert '8 до 128' in client.post('/users/register', data=data).text
    data['password'] = '12345678'
    assert client.post('/users/register', data=data).status_code == 302
    with app.app_context():
        user = User.query.filter_by(username=data['username']).one()
        assert not user.is_active and check_password_hash(user.password_hash, data['password'])
        assert user.full_name == 'Новый Пользователь'
        assert UserRole.query.filter_by(user_id=user.id, role_id=Role.query.filter_by(name='Reader').one().id).one()
    client.post('/users/login', data=data)
    with client.session_transaction() as sess:
        assert 'user_id' not in sess


def test_login_change_and_disable(accounts):
    app, client = accounts
    with client.session_transaction() as sess:
        sess['current_org_id'] = 'stale'
    assert client.post('/users/login', data={'username': 'admin', 'password': 'test-admin-password'}).status_code == 302
    with client.session_transaction() as sess:
        assert 'current_org_id' not in sess
    data = {'old_password': 'test-admin-password', 'new_password': 'a different long phrase', 'confirm_password': 'a different long phrase'}
    other = app.test_client()
    other.post('/users/login', data={'username': 'admin', 'password': data['old_password']})
    assert client.post('/users/change_password', data=data).status_code == 302
    assert other.get('/users/profile').status_code == 401
    with client.session_transaction() as sess:
        assert sess['user_id']
    with app.app_context():
        user = User.query.filter_by(username='admin').one()
        assert check_password_hash(user.password_hash, data['new_password'])
        user.is_active = False
        db.session.commit()
    assert client.get('/users/profile').status_code == 401
    with client.session_transaction() as sess:
        assert 'user_id' not in sess


def test_password_generator():
    value = generate_password(4)
    assert len(value) == 4
    for group in (string.ascii_lowercase, string.ascii_uppercase, string.digits, string.punctuation):
        assert set(value).intersection(group)
    assert generate_password(12, False, False, False).islower()


def test_revoke_other_sessions(accounts):
    from templates.auth.session_security import enforce_browser_security
    app, current = accounts
    app.before_request(enforce_browser_security)
    other = app.test_client()
    creds = {'username': 'admin', 'password': 'test-admin-password'}
    path = '/users/sessions/revoke-others'
    for client in (current, other):
        client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
        assert client.post('/users/login', data=creds).status_code == 302
    assert path in current.get('/users/profile').text
    assert current.get(path).status_code == 405
    data = {'current_password': creds['password']}
    assert current.post(path, data=data, headers={'Origin': 'https://other.example'}).status_code == 403
    assert current.post(path, data={'current_password': 'wrong'}).status_code == 302
    assert other.get('/users/profile').status_code == 200
    assert current.post(path, data=data).status_code == 302
    assert current.get('/users/profile').status_code == 200
    assert other.get('/users/profile').status_code == 401
    assert other.post(path, data=data).status_code == 401
    assert other.post('/users/login', data=creds).status_code == 302
    assert other.get('/users/profile').status_code == 200


def test_reauth_shares_login_quota(accounts, monkeypatch):
    from types import SimpleNamespace
    from templates.auth import throttle
    monkeypatch.setattr(throttle, 'time', SimpleNamespace(time=lambda: 1800000000))
    _, client = accounts
    creds = {'username': 'admin', 'password': 'test-admin-password'}
    client.post('/users/login', data=creds)
    for _ in range(9):
        client.post('/users/sessions/revoke-others', data={'current_password': 'wrong'})
    for path in ('/users/sessions/revoke-others', '/users/change_password', '/users/login'):
        reply = client.post(path, data=creds)
        assert reply.status_code == 429 and reply.headers['Retry-After'] == '300'


def test_login_window(accounts, monkeypatch):
    from templates.auth import throttle
    from types import SimpleNamespace
    app, client = accounts
    clock = [1800000000]
    monkeypatch.setattr(throttle, 'time', SimpleNamespace(time=lambda: clock[0]))
    creds = {'username': 'admin', 'password': 'wrong'}
    for _ in range(10):
        assert client.post('/users/login', data=creds).status_code == 200
    creds['password'] = 'test-admin-password'
    reply = app.test_client().post('/users/login', data=creds, environ_base={'REMOTE_ADDR': '127.0.0.2'})
    assert reply.status_code == 429 and int(reply.headers['Retry-After']) == 300
    clock[0] += 300
    assert client.post('/users/login', data=creds).status_code == 302
