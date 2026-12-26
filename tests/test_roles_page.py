import os
import sys
import pytest
from flask import Flask, g
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy.pool import StaticPool
from werkzeug.security import generate_password_hash
from config import config
from templates.roles.permissions import Permissions
from templates.base.database_helper import db as flask_db
from models import User, UserRole
from templates.roles.database_roles import save_role
from templates.roles.permissions import Role as DomainRole
from templates.roles.roles_page import bluprint_roles_routes
from templates.auth.session_security import credential_stamp
from templates.roles.database_roles import create_roles_tables


@pytest.fixture()
def sqlite_roles_client():
    app = Flask('roles-admin-test')
    app.config.update(TESTING=True, SECRET_KEY='test-secret', SQLALCHEMY_DATABASE_URI='sqlite://',
                      SQLALCHEMY_ENGINE_OPTIONS={'poolclass': StaticPool, 'connect_args': {'check_same_thread': False}})
    flask_db.init_app(app)
    app.register_blueprint(bluprint_roles_routes)
    app.context_processor(lambda: {'menu': []})
    @app.before_request
    def set_test_admin_permissions():
        g._cached_permissions = [Permissions.roles_read, Permissions.roles_manage, Permissions.organizations_manage_all, Permissions.users_read]
    with app.app_context():
        flask_db.create_all()
        create_roles_tables(flask_db.session)
        admin = User(id=1, username='admin-test', password_hash='test-hash', is_active=True)
        flask_db.session.add(admin)
        role = DomainRole(None, 'AdminTest', permissions={Permissions.roles_read, Permissions.roles_manage, Permissions.organizations_manage_all, Permissions.users_read})
        save_role(role, db=flask_db.session)
        flask_db.session.add(UserRole(user_id=admin.id, role_id=role.id))
        unused = DomainRole(None, 'Unused', permissions={Permissions.users_read})
        save_role(unused, db=flask_db.session)
        flask_db.session.commit()
        stamp = credential_stamp(admin)
        from models import Role as ORMRole
        role_ids = {row.name: row.id for row in flask_db.session.query(ORMRole).all()}
        yield app, stamp, role_ids
        flask_db.session.remove()
        flask_db.drop_all()


def test_role_deletion_requires_post_and_blocks_assigned(sqlite_roles_client):
    app, stamp, ids = sqlite_roles_client
    client = app.test_client()
    with client.session_transaction() as session:
        session['user_id'] = 1
        session['credential_stamp'] = stamp
        session['browser_csrf_token'] = 'test-csrf'
        from auth_fixture import fixture_login
        fixture_login(client, session)
    assert client.get(f"/delete_role/{ids['Unused']}").status_code == 405
    blocked = client.post(f"/delete_role/{ids['AdminTest']}", data={"csrf_token": "test-csrf"})
    assert blocked.status_code == 302
    with client.session_transaction() as session:
        assert any('сначала переназначьте' in message for category, message in session['_flashes'])
    with app.app_context():
        from models import Role as ORMRole
        assert flask_db.session.get(ORMRole, ids['AdminTest']) is not None
    deleted = client.post(f"/delete_role/{ids['Unused']}", data={"csrf_token": "test-csrf"})
    assert deleted.status_code == 302
    with app.app_context():
        from models import Role as ORMRole
        assert flask_db.session.get(ORMRole, ids['Unused']) is None

def csrf_data(client, **values):
    with client.session_transaction() as state:
        token = state.setdefault('browser_csrf_token', 'test-csrf')
    return {'csrf_token': token, **values}

def create_role_in_db(name, description, permissions=None):
    from templates.roles.database_roles import save_role
    from templates.roles.permissions import Role as DomainRole

    role = DomainRole(id=None, name=name, description=description, permissions=set(permissions or []))
    save_role(role, commit=True)
    return role


def test_roles_page_list(logged_in_admin):
    response = logged_in_admin.get('/roles')

    assert response.status_code == 200
    text = response.data.decode('utf-8')
    assert 'Управление ролями' in text


def test_create_role_get(logged_in_admin):
    response = logged_in_admin.get('/create_role')

    assert response.status_code == 200
    text = response.data.decode('utf-8')
    assert 'Создание роли' in text
    assert 'Имя роли' in text


def test_create_role_post_creates_role(logged_in_admin):
    response = logged_in_admin.post(
        '/create_role',
        data=csrf_data(logged_in_admin, **{
            'name': 'TestRole',
            'description': 'Тестовая роль',
            'roles_read': 'on',
            'roles_manage': 'on',
        }),
        follow_redirects=True,
    )

    assert response.status_code == 200
    assert b'TestRole' in response.data

    from models import Role as ORMRole
    role = ORMRole.query.filter_by(name='TestRole').first()
    assert role is not None
    assert role.description == 'Тестовая роль'


def test_edit_role_get_and_post(logged_in_admin):
    from templates.roles.permissions import Role as DomainRole
    role = create_role_in_db(
        name='EditableRole',
        description='Before edit',
        permissions={Permissions.roles_read},
    )
    role_id = role.id

    response = logged_in_admin.get(f'/edit_role/{role_id}')
    assert response.status_code == 200
    text = response.data.decode('utf-8')
    assert 'Редактирование роли' in text
    assert 'EditableRole' in text

    response = logged_in_admin.post(
        f'/edit_role/{role_id}',
        data=csrf_data(logged_in_admin, **{
            'name': 'EditableRole',
            'description': 'After edit',
            'roles_read': 'on',
            'roles_manage': 'on',
        }),
        follow_redirects=True,
    )

    assert response.status_code == 200
        
    from models import Role as ORMRole
    updated_role = ORMRole.query.get(role_id)
    assert updated_role is not None
    assert updated_role.description == 'After edit'


def test_delete_role(logged_in_admin):
    role = create_role_in_db(
        name='DeletableRole',
        description='For deletion',
        permissions={Permissions.roles_read},
    )
    role_id = role.id

    assert logged_in_admin.get(f'/delete_role/{role_id}').status_code == 405
    response = logged_in_admin.post(f'/delete_role/{role_id}', data=csrf_data(logged_in_admin), follow_redirects=True)
    assert response.status_code == 200
    assert b'DeletableRole' not in response.data

    from models import Role as ORMRole
    assert ORMRole.query.get(role_id) is None


def test_delete_assigned_role_is_blocked(logged_in_admin):
    from models import Role as ORMRole, UserRole, User
    from templates.roles.permissions import Role as DomainRole
    role = DomainRole(id=None, name='AssignedRole', description='Assigned', permissions={Permissions.users_read})
    from templates.roles.database_roles import save_role
    save_role(role)
    user = User.query.filter_by(username='admin').first()
    from templates.base.database_helper import db
    db.session.add(UserRole(user_id=user.id, role_id=role.id))
    db.session.commit()

    response = logged_in_admin.post(f'/delete_role/{role.id}', data=csrf_data(logged_in_admin), follow_redirects=True)
    assert response.status_code == 200
    assert 'сначала переназначьте' in response.get_data(as_text=True)
    assert ORMRole.query.get(role.id) is not None


def test_new_legacy_permission_cannot_be_granted(logged_in_admin):
    response = logged_in_admin.post('/create_role', data=csrf_data(logged_in_admin,
        name='Attempted compatibility grant', chat='chat'))
    assert response.status_code == 400
    from models import Role as ORMRole
    assert ORMRole.query.filter_by(name='Attempted compatibility grant').first() is None
