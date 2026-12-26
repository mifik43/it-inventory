"""Regression cases for scoped user administration and privilege delegation."""
from pathlib import Path

import pytest
from flask import Flask

from auth_fixture import fixture_login
from models import LoginSession, Organization, Permission, Role, User, UserRole, db
from templates.auth.session_security import credential_stamp, enforce_browser_security
from templates.auth.users import bluprint_user_routes
from templates.chat.chat_models import ChatPushSubscription  # register chat tables before creating schema
from templates.roles.database_roles import create_roles_tables
from templates.roles.roles_page import bluprint_roles_routes


@pytest.fixture
def admin_app(tmp_path):
    app = Flask('delegation-test', root_path=str(Path(__file__).resolve().parents[1]), instance_path=str(tmp_path))
    app.config.update(TESTING=True, SECRET_KEY='test-only', SQLALCHEMY_DATABASE_URI='sqlite://')
    db.init_app(app)
    app.register_blueprint(bluprint_user_routes, url_prefix='/users')
    app.register_blueprint(bluprint_roles_routes)
    app.before_request(enforce_browser_security)
    with app.app_context():
        db.create_all()
        create_roles_tables(db.session)
        role_rights = {
            'LocalManager': ['users_read', 'users_manage'],
            'LocalReader': ['users_read'],
            'Elevated': ['password_manager_manage'],
            'LocalRoleManager': ['roles_read', 'roles_manage'],
            'GlobalRoleManager': ['roles_read', 'roles_manage', 'organizations_manage_all'],
        }
        for name, rights in role_rights.items():
            db.session.add(Role(name=name, permissions=Permission.query.filter(Permission.name.in_(rights)).all()))
        db.session.add_all([Organization(id=1, name='OfficeOne'), Organization(id=2, name='OfficeTwo')])
        db.session.flush()
        for uid, org, role in [(1, None, 'SuperAdmin'), (2, 1, 'LocalManager'), (3, 1, 'LocalReader'),
                               (4, 2, 'LocalReader'), (5, 1, 'Elevated'), (6, 1, 'LocalRoleManager'),
                               (7, None, 'GlobalRoleManager')]:
            db.session.add(User(id=uid, organization_id=org, username=f'user{uid}', password_hash='unused', is_active=True))
            db.session.add(UserRole(user_id=uid, role_id=Role.query.filter_by(name=role).one().id))
        db.session.commit()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


def login(app, uid, org=1):
    client = app.test_client()
    client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
    with app.app_context():
        stamp = credential_stamp(db.session.get(User, uid))
    with client.session_transaction() as state:
        state.update(user_id=uid, current_org_id=org, credential_stamp=stamp, browser_csrf_token='test-csrf')
        fixture_login(client, state)
    return client


def role(app, name):
    with app.app_context():
        return Role.query.filter_by(name=name).one().id


def create(client, role_id, org=1, **values):
    return client.post('/users/admin/create', data={
        'username': 'newuser', 'last_name': 'Test', 'first_name': 'User', 'password': 'valid-test-password',
        'organization_id': org, 'roles': role_id, 'csrf_token': 'test-csrf', **values})


def test_scoped_manager_cannot_grant_privileged_roles_or_foreign_org(admin_app):
    client = login(admin_app, 2)
    assert create(client, role(admin_app, 'SuperAdmin')).status_code == 403
    assert create(client, role(admin_app, 'Elevated')).status_code == 403
    assert create(client, role(admin_app, 'LocalReader'), org=2).status_code == 403
    assert create(client, role(admin_app, 'LocalReader'), csrf_token='invalid').status_code == 403
    assert create(client, role(admin_app, 'LocalReader')).status_code == 302
    with admin_app.app_context():
        new = User.query.filter_by(username='newuser').one()
        assert new.organization_id == 1
        assert UserRole.query.filter_by(user_id=new.id, role_id=role(admin_app, 'LocalReader')).one()


def test_no_self_or_higher_or_cross_org_user_management(admin_app):
    client = login(admin_app, 2)
    for uid, status in [(1, 404), (2, 403), (4, 404), (5, 403)]:
        assert client.post(f'/users/admin/toggle_active/{uid}', data={'csrf_token': 'test-csrf'}).status_code == status
    user = login(admin_app, 3)
    assert client.post('/users/admin/toggle_active/3', data={'csrf_token': 'test-csrf'}).status_code == 302
    assert client.post('/users/admin/toggle_active/3', data={'csrf_token': 'test-csrf'}).status_code == 302
    with admin_app.app_context():
        assert db.session.get(User, 3).is_active
        assert not LoginSession.query.filter_by(user_id=3).first()
    assert user.get('/users/admin').status_code == 403


def test_role_management_requires_global_scope_and_delegable_rights(admin_app):
    assert login(admin_app, 6).post('/create_role', data={'name': 'Forbidden', 'csrf_token': 'test-csrf'}).status_code == 403
    client = login(admin_app, 7, 'all')
    assert client.post('/create_role', data={'name': 'Forbidden', 'csrf_token': 'test-csrf', 'password_manager_manage': 'on'}).status_code == 403
    assert client.post('/create_role', data={'name': 'SuperAdmin', 'csrf_token': 'test-csrf'}).status_code == 403
    assert client.post(f"/edit_role/{role(admin_app, 'Elevated')}", data={'name': 'Elevated', 'csrf_token': 'test-csrf'}).status_code == 403
    assert client.post('/create_role', data={'name': 'Delegated', 'csrf_token': 'test-csrf', 'roles_read': 'on'}).status_code == 302


def test_grouped_role_form_and_strict_permission_fields(admin_app):
    from jinja2 import ChoiceLoader, DictLoader
    from werkzeug.datastructures import MultiDict

    admin_app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), admin_app.jinja_loader,
    ])
    client = login(admin_app, 7, 'all')
    html = client.get('/create_role').text
    assert 'Разрешения по разделам' in html and 'Устаревшие ключи совместимости' not in html
    assert 'name="chat"' not in html and 'name="chat_access"' in html
    assert 'name="remote_connect"' in html and 'Нельзя назначить' in html
    assert client.post('/create_role', data={'name': 'Invalid', 'csrf_token': 'test-csrf',
                                           'nonexistent_permission': 'on'}).status_code == 400
    assert client.post('/create_role', data={'name': 'Invalid', 'csrf_token': 'test-csrf',
                                           'roles_read': 'remote_connect'}).status_code == 400
    assert client.post('/create_role', data=MultiDict([
        ('name', 'Duplicate'), ('csrf_token', 'test-csrf'),
        ('roles_read', 'on'), ('roles_read', 'on'),
    ])).status_code == 400
    assert client.post('/create_role', data={'name': 'Forbidden', 'csrf_token': 'test-csrf',
                                           'remote_connect': 'remote_connect'}).status_code == 403
    assert client.post('/create_role', data={'name': 'Permitted', 'csrf_token': 'test-csrf',
                                           'roles_read': 'roles_read'}).status_code == 302
    assert 'name="roles_read"' in client.get(f"/edit_role/{role(admin_app, 'Permitted')}").text
    with admin_app.app_context():
        assert Role.query.filter_by(name='Invalid').count() == 0
        assert {p.name for p in Role.query.filter_by(name='Permitted').one().permissions} == {'roles_read'}
