from pathlib import Path
import os

os.environ.setdefault('KKM_POLLER_ENABLED', 'false')

import pytest
import pandas as pd
from flask import Flask, g
from jinja2 import ChoiceLoader, DictLoader

from datetime import date

from models import Device, GuestWifi, ModuleSettings, Organization, Provider, Shift, SoftwareCube, User, UserRole, db
from templates.auth.session_security import credential_stamp
from templates.base.database_helper import db as database
from templates.dashboard.scope import (
    dashboard_module_access, dashboard_quick_actions, organization_dashboard_query, personal_upcoming_shifts,
)
from templates.kkm.kkm_routes import bluprint_kkm
from templates.kkm.kkm_routes import require_global_kkm_access
from templates.providers.providers import bluprint_provider_routes
from templates.organizations.organizations import bluprint_organizations_routes
from templates.guest_wifi.guest_wify import bluprint_guest_wifi_routes
from templates.cubes.cubes import bluprint_cubes_routes
from templates.dashboard.scope import dashboard_organization_ids
from templates.roles.database_roles import save_role
from templates.roles.permissions import Permissions as P, Role


@pytest.fixture
def provider_scope_app():
    app = Flask('provider-scope-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='provider-test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}),
        DictLoader({'cubes/cubes.html': '{% for cube in cubes %}{{ cube.name }}{% endfor %}'}),
        DictLoader({'dashboard/index.html': '{% for device in recent_devices %}{{ device.name }}{% endfor %}{% for provider in active_providers %}{{ provider.name }}{% endfor %}{% for cube in cubes_list %}{{ cube.name }}{% endfor %}{% for action in quick_actions %}{{ action.label }}{% endfor %}'}),
        app.jinja_loader,
    ])
    app.register_blueprint(bluprint_provider_routes)
    app.register_blueprint(bluprint_organizations_routes)
    app.register_blueprint(bluprint_kkm)
    app.register_blueprint(bluprint_guest_wifi_routes)
    app.register_blueprint(bluprint_cubes_routes)
    app.add_url_rule('/', endpoint='index', view_func=lambda: '')
    app.add_url_rule('/stub/devices', endpoint='devices.devices', view_func=lambda: '')
    app.add_url_rule('/export/<data_type>', endpoint='export_data', view_func=lambda data_type: '')
    app.add_url_rule('/import/<data_type>', endpoint='import_data', view_func=lambda data_type: '')
    database.init_app(app)
    with app.app_context():
        database.create_all()
        organization_a = Organization(id=1, name='ИП Ахмарова')
        organization_b = Organization(id=2, name='ИП Бирюкова')
        root_org = Organization(id=10, name='Головная организация')
        database.session.add_all([root_org, organization_a, organization_b])
        role = Role(None, 'Provider managers', permissions={
            P.providers_read, P.providers_manage, P.guest_wifi_read, P.guest_wifi_manage,
            P.cubes_read, P.cubes_manage,
        })
        organization_role = Role(None, 'Organization managers', permissions={
            P.organizations_read, P.organizations_manage, P.organizations_manage_children,
        })
        super_role = Role(None, 'SuperAdmin', permissions={
            P.providers_read, P.providers_manage, P.guest_wifi_read, P.guest_wifi_manage,
            P.cubes_read, P.cubes_manage, P.organizations_manage_all,
        })
        save_role(role, db=database.session, commit=False)
        save_role(organization_role, db=database.session, commit=False)
        save_role(super_role, db=database.session, commit=False)
        users = [
            User(id=1, username='akhmarova', password_hash='unused', organization_id=1),
            User(id=2, username='biryukova', password_hash='unused', organization_id=2),
            User(id=3, username='unassigned', password_hash='unused', organization_id=None),
            User(id=4, username='superadmin', password_hash='unused', organization_id=None),
        ]
        database.session.add_all(users)
        database.session.flush()
        database.session.add_all([
            UserRole(user_id=1, role_id=role.id),
            UserRole(user_id=1, role_id=organization_role.id),
            UserRole(user_id=2, role_id=role.id),
            UserRole(user_id=3, role_id=role.id),
            UserRole(user_id=4, role_id=super_role.id),
        ])
        database.session.get(Organization, 1).parent_id = 10
        database.session.get(Organization, 2).parent_id = 10
        database.session.add_all([
            Provider(id=1, name='Провайдер Ахмаровой', service_type='Интернет',
                     object_location='Офис А', city='Москва', organization_id=1),
            Provider(id=2, name='Провайдер Бирюковой', service_type='Интернет',
                     object_location='Офис Б', city='Москва', organization_id=2),
            Provider(id=3, name='Без организации', service_type='Интернет',
                     object_location='Склад', city='Москва', organization_id=None),
            GuestWifi(id=1, city='Москва А', organization_id=1, ssid='WIFI_A', price=100),
            GuestWifi(id=2, city='Москва Б', organization_id=2, ssid='WIFI_B', price=200),
            GuestWifi(id=3, city='Legacy', organization_id=None, ssid='WIFI_LEGACY', price=300),
            SoftwareCube(id=1, name='Cube A', software_type='Office', license_type='Team',
                         object_location='A', organization_id=1),
            SoftwareCube(id=2, name='Cube B', software_type='Office', license_type='Team',
                         object_location='B', organization_id=2),
            SoftwareCube(id=3, name='Cube Legacy', software_type='Office', license_type='Team',
                         object_location='Old', organization_id=None),
        ])
        database.session.commit()
        yield app
        database.session.remove()
        database.drop_all()


def provider_client(app, user_id):
    client = app.test_client()
    with app.app_context():
        user = database.session.get(User, user_id)
        stamp = credential_stamp(user)
    with client.session_transaction() as session:
        session['user_id'] = user_id
        session['credential_stamp'] = stamp
        session['current_org_id'] = {1: 1, 2: 2, 3: None}.get(user_id, 'all')
        from auth_fixture import fixture_login
        fixture_login(client, session)
    return client


@pytest.mark.parametrize(('user_id', 'visible', 'hidden'), [
    (1, 'Провайдер Ахмаровой', 'Провайдер Бирюковой'),
    (2, 'Провайдер Бирюковой', 'Провайдер Ахмаровой'),
])
def test_provider_list_and_search_are_organization_scoped(provider_scope_app, user_id, visible, hidden):
    client = provider_client(provider_scope_app, user_id)
    for path in ('/providers', '/provider_search?q=Провайдер'):
        response = client.get(path)
        assert response.status_code == 200
        assert visible in response.text
        assert hidden not in response.text
        assert 'Без организации' not in response.text


def test_guest_wifi_list_search_export_and_crud_are_organization_scoped(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    for path in ('/guest_wifi', '/guest_wifi_search?q=WIFI'):
        response = client.get(path)
        assert response.status_code == 200
        assert 'WIFI_A' in response.text
        assert 'WIFI_B' not in response.text
        assert 'WIFI_LEGACY' not in response.text

    assert client.get('/export/guest_wifi').status_code == 200
    assert client.get('/edit_guest_wifi/2').status_code == 404
    assert client.post('/edit_guest_wifi/2', data={'city': 'changed'}).status_code == 404
    assert client.get('/delete_guest_wifi/2').status_code == 405
    assert client.post('/delete_guest_wifi/2').status_code == 404


def test_guest_wifi_create_and_edit_validate_organization_assignment(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    response = client.post('/add_guest_wifi', data={
        'city': 'Создано', 'ssid': 'NEW_WIFI', 'organization_id': '1',
    })
    assert response.status_code == 302
    with provider_scope_app.app_context():
        created = GuestWifi.query.filter_by(ssid='NEW_WIFI').one()
        assert created.organization_id == 1

    assert client.post('/add_guest_wifi', data={
        'city': 'Чужое', 'ssid': 'FOREIGN_WIFI', 'organization_id': '2',
    }).status_code == 403
    assert client.post('/edit_guest_wifi/1', data={
        'city': 'Перенос', 'organization_id': '2',
    }).status_code == 403
    with provider_scope_app.app_context():
        assert database.session.get(GuestWifi, 1).organization_id == 1


def test_guest_wifi_global_admin_can_access_unassigned_rows(provider_scope_app):
    response = provider_client(provider_scope_app, 4).get('/guest_wifi')
    assert response.status_code == 200
    assert 'WIFI_A' in response.text
    assert 'WIFI_B' in response.text
    assert 'WIFI_LEGACY' in response.text


def test_cube_list_search_and_crud_are_organization_scoped(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    for path in ('/cubes', '/cube_search?q=Cube'):
        response = client.get(path)
        assert response.status_code == 200
        assert 'Cube A' in response.text
        assert 'Cube B' not in response.text
        assert 'Cube Legacy' not in response.text
    assert client.get('/edit_cube/2').status_code == 404
    assert client.post('/edit_cube/2', data={}).status_code == 404
    assert client.get('/delete_cube/2').status_code == 405
    assert client.post('/delete_cube/2').status_code == 404


def test_cube_create_assignment_is_validated(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    form = {
        'name': 'Cube New', 'software_type': 'Office', 'license_type': 'Team',
        'object_location': 'A', 'city': 'Moscow', 'status': 'Активен',
    }
    assert client.post('/add_cube', data={**form, 'organization_id': '1'}).status_code == 302
    assert client.post('/add_cube', data={**form, 'organization_id': '2'}).status_code == 400
    with provider_scope_app.app_context():
        created = SoftwareCube.query.filter_by(name='Cube New').one()
        assert created.organization_id == 1


def test_cube_export_scopes_organization_and_global_admin_can_see_legacy(provider_scope_app):
    from templates.auth.session_security import credential_stamp
    from excel_utils import scoped_export_query

    with provider_scope_app.app_context(), provider_scope_app.test_request_context('/export/cubes.cubes'):
        from flask import session
        session.update(user_id=1, current_org_id=1,
                       credential_stamp=credential_stamp(database.session.get(User, 1)))
        from templates.auth.login_sessions import issue_session
        issue_session(session["user_id"], session)
        db.session.commit()
        _, query = scoped_export_query('cubes.cubes')
        assert [cube.name for cube in query.all()] == ['Cube A']

    with provider_scope_app.app_context(), provider_scope_app.test_request_context('/export/cubes.cubes'):
        from flask import session
        session.update(user_id=4, current_org_id='all',
                       credential_stamp=credential_stamp(database.session.get(User, 4)))
        from templates.auth.login_sessions import issue_session
        issue_session(session["user_id"], session)
        db.session.commit()
        _, query = scoped_export_query('cubes.cubes')
        assert {cube.name for cube in query.all()} == {'Cube A', 'Cube B', 'Cube Legacy'}


def test_cube_excel_import_uses_selected_org_and_rejects_foreign_org(provider_scope_app):
    from io import BytesIO
    from excel_utils import import_from_excel

    def workbook(org_id):
        output = BytesIO()
        pd.DataFrame([{
            'name': f'Imported {org_id}', 'software_type': 'Office', 'license_type': 'Team',
            'object_location': 'A', 'organization_id': org_id,
        }]).to_excel(output, index=False)
        output.seek(0)
        return output

    with provider_scope_app.test_request_context('/import/cubes.cubes'):
        from flask import session
        session.update(user_id=1, current_org_id=1,
                       credential_stamp=credential_stamp(database.session.get(User, 1)))
        from templates.auth.login_sessions import issue_session
        issue_session(session["user_id"], session)
        db.session.commit()
        success, _ = import_from_excel(workbook(2), 'cubes.cubes')
        assert not success
        success, _ = import_from_excel(workbook(None), 'cubes.cubes')
        assert success
        assert SoftwareCube.query.filter_by(name='Imported None').one().organization_id == 1


def test_organization_list_is_scoped_to_user_organization(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    response = client.get('/organizations')
    assert response.status_code == 200
    assert 'ИП Ахмарова' in response.text
    assert 'ИП Бирюкова' not in response.text
    assert client.get('/edit_organization/2').status_code == 404
    assert client.get('/delete_organization/2').status_code == 405
    assert client.post('/delete_organization/2').status_code == 404
    assert client.get('/hierarchy').status_code == 200
    assert client.get('/users').status_code == 200
    assert client.get('/reports/activity').status_code == 200


def test_organization_management_honors_child_scope(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    with provider_scope_app.app_context():
        database.session.get(Organization, 2).parent_id = 1
        role = Role(None, 'Organization child manager', permissions={
            P.organizations_read, P.organizations_manage, P.organizations_manage_children,
        })
        save_role(role, db=database.session)
        database.session.add(UserRole(user_id=1, role_id=role.id))
        database.session.commit()
    assert client.get('/edit_organization/2').status_code == 200
    assert client.get('/delete_organization/2').status_code == 405
    with provider_scope_app.app_context():
        assert database.session.get(Organization, 2) is not None
    assert client.post('/delete_organization/2').status_code == 302
    with provider_scope_app.app_context():
        assert database.session.get(Organization, 2) is not None
        assert database.session.get(User, 2).organization_id == 2
    users_response = client.get('/users')
    report_response = client.get('/reports/activity')
    assert users_response.status_code == 200 and 'ИП Бирюкова' in users_response.text
    assert report_response.status_code == 200 and 'ИП Бирюкова' in report_response.text


def test_organization_dashboard_query_excludes_foreign_and_unassigned_records(provider_scope_app):
    with provider_scope_app.app_context():
        assert {provider.id for provider in organization_dashboard_query(Provider, 1).all()} == {1}
        assert {provider.id for provider in organization_dashboard_query(Provider, [1, 2]).all()} == {1, 2}
        assert organization_dashboard_query(Provider, 999).count() == 0
        assert organization_dashboard_query(Provider, None).count() == 0


def test_dashboard_http_hides_unauthorized_data_and_respects_selected_organization(provider_scope_app):
    from app import app as production_app, index as dashboard_index

    with provider_scope_app.app_context():
        database.session.add_all([
            Device(id=91, name='SECRET_DEVICE_A', type='router', location='A', status='active', organization_id=1),
            Device(id=92, name='SECRET_DEVICE_B', type='router', location='B', status='active', organization_id=2),
        ])
        database.session.commit()
        role = Role(None, 'Dashboard limited', permissions={P.devices_read})
        save_role(role, db=database.session)
        limited_user = User(id=5, username='dashboard_limited', password_hash='unused', organization_id=1)
        database.session.add(limited_user)
        database.session.flush()
        database.session.add(UserRole(user_id=limited_user.id, role_id=role.id))
        database.session.commit()
    provider_scope_app.view_functions['index'] = dashboard_index
    provider_scope_app.jinja_loader = ChoiceLoader([
        DictLoader({'dashboard/ip_index.html': '{% for device in recent_devices %}{{ device.name }}{% endfor %}'}),
        production_app.jinja_loader,
    ])

    client = provider_client(provider_scope_app, 5)
    response = client.get('/')
    assert response.status_code == 200
    assert 'SECRET_DEVICE_A' in response.text
    assert 'SECRET_DEVICE_B' not in response.text
    assert 'Провайдер Ахмаровой' not in response.text
    with client.session_transaction() as sess:
        sess['current_org_id'] = '2'
    response = client.get('/')
    assert response.status_code == 200
    assert 'SECRET_DEVICE_A' not in response.text
    assert 'SECRET_DEVICE_B' not in response.text


def test_global_admin_dashboard_all_mode_and_selected_organization(provider_scope_app):
    from app import app as production_app, index as dashboard_index

    with provider_scope_app.app_context():
        database.session.add_all([
            Device(id=93, name='ADMIN_DEVICE_A', type='router', location='A', status='active', organization_id=1),
            Device(id=94, name='ADMIN_DEVICE_B', type='router', location='B', status='active', organization_id=2),
        ])
        role = Role(None, 'Dashboard device reader', permissions={P.devices_read})
        save_role(role, db=database.session)
        database.session.add(UserRole(user_id=4, role_id=role.id))
        database.session.commit()

    provider_scope_app.view_functions['index'] = dashboard_index
    provider_scope_app.jinja_loader = ChoiceLoader([
        DictLoader({'dashboard/index.html': '{% for device in recent_devices %}{{ device.name }}{% endfor %}'}),
        production_app.jinja_loader,
    ])
    client = provider_client(provider_scope_app, 4)

    response = client.get('/')
    assert response.status_code == 200
    assert 'ADMIN_DEVICE_A' in response.text
    assert 'ADMIN_DEVICE_B' in response.text

    with client.session_transaction() as sess:
        sess['current_org_id'] = '1'
    response = client.get('/')
    assert response.status_code == 200
    assert 'ADMIN_DEVICE_A' in response.text
    assert 'ADMIN_DEVICE_B' not in response.text


def test_dashboard_organization_scope_only_allows_global_mode_for_global_admin(provider_scope_app):
    with provider_scope_app.app_context():
        regular_user = database.session.get(User, 1)
        admin_user = database.session.get(User, 4)
        assert dashboard_organization_ids(regular_user, 'all', global_admin=False, visible_ids={1}) == (1,)
        assert dashboard_organization_ids(admin_user, 'all', global_admin=True, visible_ids={1, 2}) == (1, 2)
        assert dashboard_organization_ids(regular_user, '2', global_admin=False, visible_ids={1}) == ()


def test_dashboard_quick_actions_match_route_permissions_and_module_state(provider_scope_app):
    with provider_scope_app.app_context():
        db.session.add_all([
            ModuleSettings(module_key=key, display_name=key, is_enabled=True)
            for key in ('chat', 'todo', 'devices', 'shifts', 'search')
        ])
        db.session.commit()

        actions = dashboard_quick_actions({P.todo_manage, P.devices_manage, P.shifts_manage, P.chat_access})
        endpoints = {action['endpoint'] for action in actions}
        assert 'chat.chat_page' in endpoints
        assert 'shifts.shifts_list' in endpoints
        assert 'todo.todo' not in endpoints
        assert 'devices.devices' not in endpoints
        assert 'global_search.index' not in endpoints

        endpoints = {action['endpoint'] for action in dashboard_quick_actions({
            P.devices_read, P.devices_manage,
        })}
        assert 'devices.devices' in endpoints
        assert 'global_search.index' in endpoints

        endpoints = {action['endpoint'] for action in dashboard_quick_actions({P.devices_manage})}
        assert 'global_search.index' not in endpoints

        db.session.query(ModuleSettings).filter_by(module_key='chat').one().is_enabled = False
        db.session.query(ModuleSettings).filter_by(module_key='shifts').one().is_enabled = False
        db.session.commit()
        endpoints = {action['endpoint'] for action in dashboard_quick_actions({P.shifts_read})}
        assert 'chat.chat_page' not in endpoints
        assert 'shifts.shifts_list' not in endpoints


def test_organization_dashboard_modules_require_read_permission_and_enabled_module(provider_scope_app):
    with provider_scope_app.app_context():
        db.session.add_all([
            ModuleSettings(module_key=key, display_name=key, is_enabled=True)
            for key in ('devices', 'providers', 'guest_wifi', 'cubes')
        ])
        db.session.commit()
        access = dashboard_module_access({P.guest_wifi_read, P.providers_manage})
        assert access == {
            'devices': False, 'providers': False, 'guest_wifi': True, 'cubes': False,
            'users': False, 'articles': False, 'notes': False, 'shifts': False,
            'kkm': False, 'expenses': False, 'todo': False, 'deadlines': False,
        }
        db.session.query(ModuleSettings).filter_by(module_key='guest_wifi').one().is_enabled = False
        db.session.commit()
        assert not dashboard_module_access({P.guest_wifi_read})['guest_wifi']
        assert not dashboard_module_access({P.devices_read})['deadlines']
        assert dashboard_module_access({P.devices_read, P.deadlines_read})['deadlines']


def test_global_dashboard_access_requires_read_permissions_and_enabled_modules(provider_scope_app):
    with provider_scope_app.app_context():
        db.session.add_all([
            ModuleSettings(module_key=key, display_name=key, is_enabled=True)
            for key in ('devices', 'providers', 'guest_wifi', 'cubes', 'users',
                        'articles', 'notes', 'shifts', 'kkm', 'expenses')
        ])
        db.session.commit()
        access = dashboard_module_access({P.devices_manage, P.guest_wifi_read, P.kkm_manage})
        assert access['devices'] is False
        assert access['guest_wifi'] is True
        assert access['kkm'] is False
        assert access['shifts'] is False
        db.session.query(ModuleSettings).filter_by(module_key='guest_wifi').one().is_enabled = False
        db.session.commit()
        assert dashboard_module_access({P.guest_wifi_read})['guest_wifi'] is False


def test_manage_all_permission_does_not_make_dashboard_global_admin(provider_scope_app):
    from templates.providers.providers import is_provider_superadmin, provider_organization_ids

    with provider_scope_app.app_context():
        user = database.session.get(User, 1)
        role = Role(None, 'Broad scope, not admin', permissions={P.organizations_manage_all})
        save_role(role, db=database.session)
        database.session.add(UserRole(user_id=user.id, role_id=role.id))
        database.session.commit()

        assert not is_provider_superadmin(user)
        assert provider_organization_ids(user) == {1}
        visible = organization_dashboard_query(Provider, provider_organization_ids(user)).all()
        assert {provider.id for provider in visible} == {1}


def test_dashboard_scope_includes_child_orgs_only_with_children_permission(provider_scope_app):
    from templates.providers.providers import provider_organization_ids

    with provider_scope_app.app_context():
        user = database.session.get(User, 1)
        database.session.get(Organization, 2).parent_id = 1
        from templates.roles.database_roles import read_roles_for_user, save_role_permissions
        existing_role = next(role for role in read_roles_for_user(user.id, db=database.session)
                             if role.name == 'Organization managers')
        existing_role.permissions.discard(P.organizations_manage_children)
        save_role_permissions(existing_role, db=database.session)
        assert provider_organization_ids(user) == {1}
        role = Role(None, 'Child scope', permissions={P.organizations_manage_children})
        save_role(role, db=database.session)
        database.session.add(UserRole(user_id=user.id, role_id=role.id))
        database.session.commit()

        ids = provider_organization_ids(user)
        assert ids == {1, 2}
        visible = organization_dashboard_query(Provider, ids).all()
        assert {provider.id for provider in visible} == {1, 2}


def test_personal_upcoming_shifts_include_only_user_and_matching_legacy_rows(provider_scope_app):
    with provider_scope_app.app_context():
        user = database.session.get(User, 1)
        user.full_name = 'Иван Иванов'
        database.session.add_all([
            Shift(id=101, user_id=1, organization_id=1, employee_name='Иван Иванов',
                  shift_date=date(2026, 12, 18), shift_type='День'),
            Shift(id=102, organization_id=None, employee_name='Иван Иванов',
                  shift_date=date(2026, 12, 19), shift_type='Вечер'),
            Shift(id=103, organization_id=1, employee_name='Другой сотрудник',
                  shift_date=date(2026, 12, 18), shift_type='День'),
            Shift(id=104, organization_id=None, employee_name='akhmarova',
                  shift_date=date(2026, 12, 18), shift_type='День'),
            Shift(id=105, organization_id=2, employee_name='Иван Иванов',
                  shift_date=date(2026, 12, 18), shift_type='День'),
            Shift(id=106, organization_id=None, employee_name='Иван Иванов',
                  shift_date=date(2026, 12, 20), shift_type='День'),
        ])
        database.session.commit()

        rows = personal_upcoming_shifts(user, date(2026, 12, 18), date(2026, 12, 19)).all()
        assert {shift.id for shift in rows} == {101, 102, 104}


def test_kkm_permission_alone_does_not_grant_cross_organization_access(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    with provider_scope_app.app_context():
        role = Role(None, 'KKM only', permissions={P.kkm_read})
        save_role(role, db=database.session)
        database.session.add(UserRole(user_id=1, role_id=role.id))
        database.session.commit()
    with client.session_transaction() as session:
        session['user_id'] = 1
        with provider_scope_app.app_context():
            user = database.session.get(User, 1)
            session['credential_stamp'] = credential_stamp(user)
            from templates.auth.login_sessions import issue_session
            issue_session(session["user_id"], session)
            database.session.commit()
    with provider_scope_app.test_request_context('/kkm/'):
        from flask import g
        from werkzeug.exceptions import Forbidden
        user = database.session.get(User, 1)
        g._cached_user = user
        g._cached_permissions = [P.providers_read, P.providers_manage, P.kkm_read]
        with pytest.raises(Forbidden):
            require_global_kkm_access()


def test_unassigned_user_sees_no_providers_and_superadmin_sees_all(provider_scope_app):
    from templates.providers.providers import _visible_providers_query
    unassigned = provider_client(provider_scope_app, 3).get('/providers')
    assert unassigned.status_code == 200
    assert 'Провайдер Ахмаровой' not in unassigned.text
    assert 'Провайдер Бирюковой' not in unassigned.text
    assert 'Без организации' not in unassigned.text

    with provider_scope_app.app_context():
        from templates.providers.providers import is_provider_superadmin, _visible_providers_query
        admin = database.session.get(User, 4)
        assert is_provider_superadmin(admin)
        with provider_scope_app.test_request_context('/providers'):
            from flask import g
            g._cached_user = admin
            g._cached_permissions = [P.providers_read]
            query = _visible_providers_query()
            predicate = str(query.statement.compile(compile_kwargs={'literal_binds': True}))
            assert 'WHERE' not in predicate
            assert {item.id for item in query.all()} == {1, 2, 3}
    # Query-level assertion verifies all organizations and unassigned rows.


def test_manage_all_permission_without_admin_role_does_not_expose_all_providers(provider_scope_app):
    with provider_scope_app.app_context():
        role = Role(None, 'Org-wide provider manager', permissions={
            P.providers_read, P.providers_manage, P.organizations_manage_all,
        })
        save_role(role, db=database.session)
        database.session.add(UserRole(user_id=1, role_id=role.id))
        database.session.commit()
    response = provider_client(provider_scope_app, 1).get('/providers')
    assert 'Провайдер Ахмаровой' in response.text
    assert 'Провайдер Бирюковой' not in response.text
    assert 'Без организации' not in response.text


def test_child_organizations_are_visible_only_with_children_permission(provider_scope_app):
    from templates.providers.providers import _visible_providers_query
    with provider_scope_app.app_context():
        database.session.get(User, 1).organization_id = 1
        database.session.get(Organization, 1).parent_id = 10
        database.session.get(Organization, 2).parent_id = 1
        database.session.query(UserRole).filter_by(user_id=1, role_id=1).delete()
        database.session.commit()
    client = provider_client(provider_scope_app, 1)
    assert 'Провайдер Бирюковой' not in client.get('/providers').text
    with provider_scope_app.app_context():
        manager = Role(None, 'Child org manager', permissions={
            P.organizations_manage_children,
        })
        save_role(manager, db=database.session)
        database.session.add(UserRole(user_id=1, role_id=manager.id))
        database.session.commit()
        user = database.session.get(User, 1)
        with provider_scope_app.test_request_context('/providers'):
            from flask import g
            g._cached_user = user
            g._cached_permissions = [P.providers_read, P.providers_manage]
            assert {item.id for item in _visible_providers_query().all()} == {1, 2}



def test_other_organization_and_unassigned_provider_ids_are_hidden(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    for provider_id in (2, 3):
        assert client.get(f'/edit_provider/{provider_id}').status_code == 404
        assert client.get(f'/delete_provider/{provider_id}').status_code == 405
        assert client.post(f'/delete_provider/{provider_id}').status_code == 404


def test_provider_create_and_edit_cannot_change_organization(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    form = {
        'name': 'Новый провайдер', 'service_type': 'Интернет',
        'object_location': 'Офис', 'city': 'Москва', 'organization_id': '2',
    }
    response = client.post('/add_provider', data=form)
    assert response.status_code == 200
    with provider_scope_app.app_context():
        assert Provider.query.filter_by(name='Новый провайдер').count() == 0

    response = client.post('/add_provider', data={**form, 'organization_id': '1'})
    assert response.status_code == 302
    with provider_scope_app.app_context():
        created = Provider.query.filter_by(name='Новый провайдер').one()
        assert created.organization_id == 1

    response = client.post('/edit_provider/1', data={
        **form, 'name': 'Изменённый провайдер', 'organization_id': '1',
    })
    assert response.status_code == 302
    with provider_scope_app.app_context():
        changed = database.session.get(Provider, 1)
        assert changed.organization_id == 1


def test_provider_without_organization_cannot_be_assigned_by_non_superadmin(provider_scope_app):
    # Unassigned users cannot manage provider records at all.
    assert provider_client(provider_scope_app, 3).get('/add_provider').status_code == 403


def test_non_superadmin_create_without_org_field_uses_own_organization(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    response = client.post('/add_provider', data={
        'name': 'Без привязки', 'service_type': 'Интернет',
        'object_location': 'Офис', 'city': 'Москва', 'organization_id': '',
    })
    assert response.status_code == 302
    with provider_scope_app.app_context():
        provider = Provider.query.filter_by(name='Без привязки').one()
        assert provider.organization_id == 1


def test_non_superadmin_cannot_remove_provider_organization(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    with provider_scope_app.app_context():
        provider = database.session.get(Provider, 1)
        form = {
            'name': provider.name, 'service_type': provider.service_type,
            'object_location': provider.object_location, 'city': provider.city,
            'organization_id': '',
        }
    response = client.post('/edit_provider/1', data=form)
    assert response.status_code == 302
    with provider_scope_app.app_context():
        assert database.session.get(Provider, 1).organization_id == 1


def test_provider_excel_export_is_scoped_and_superadmin_can_export_unassigned(provider_scope_app):
    from excel_utils import scoped_export_query
    from flask import g, session
    with provider_scope_app.app_context():
        admin = database.session.get(User, 4)
        with provider_scope_app.test_request_context('/export/providers.providers'):
            user = database.session.get(User, 1)
            session['user_id'] = user.id
            session['credential_stamp'] = credential_stamp(user)
            session['current_org_id'] = 1
            g._cached_user = user
            g._cached_permissions = [P.providers_read]
            _, query = scoped_export_query('providers.providers')
            assert {item.id for item in query.all()} == {1}

            session['user_id'] = admin.id
            session['credential_stamp'] = credential_stamp(admin)
            from templates.auth.login_sessions import issue_session
            issue_session(session["user_id"], session)
            database.session.commit()
            session['current_org_id'] = 'all'
            g._cached_user = admin
            g._cached_permissions = [P.providers_read, P.providers_manage, P.organizations_manage_all]
            _, query = scoped_export_query('providers.providers')
            assert {item.id for item in query.all()} == {1, 2, 3}


def test_provider_excel_import_rejects_foreign_and_unassigned_rows(provider_scope_app):
    from io import BytesIO
    from excel_utils import import_from_excel

    with provider_scope_app.app_context(), provider_scope_app.test_request_context('/import/providers.providers'):
        user = database.session.get(User, 1)
        from flask import g, session
        g._cached_user = user
        g._cached_permissions = [P.providers_manage]
        session['user_id'] = user.id
        session['credential_stamp'] = credential_stamp(user)
        from templates.auth.login_sessions import issue_session
        issue_session(session["user_id"], session)
        database.session.commit()
        session['current_org_id'] = 1
        foreign = BytesIO()
        pd.DataFrame([{
            'name': 'विदेशный', 'service_type': 'Интернет',
            'object_location': 'Офис', 'city': 'Москва', 'organization_id': 2,
        }]).to_excel(foreign, index=False)
        foreign.seek(0)
        success, _ = import_from_excel(foreign, 'providers.providers')
        assert not success

        session['current_org_id'] = None
        unassigned = BytesIO()
        pd.DataFrame([{
            'name': 'Без организации импорт', 'service_type': 'Интернет',
            'object_location': 'Офис', 'city': 'Москва', 'organization_id': None,
        }]).to_excel(unassigned, index=False)
        unassigned.seek(0)
        success, message = import_from_excel(unassigned, 'providers.providers')
        assert not success
        assert 'организацию' in message
        assert Provider.query.filter_by(name='विदेशный').count() == 0
        assert Provider.query.filter_by(name='Без организации импорт').count() == 0


def test_provider_excel_import_assigns_blank_org_to_current_org(provider_scope_app):
    from io import BytesIO
    from excel_utils import import_from_excel
    from flask import g, session

    with provider_scope_app.app_context(), provider_scope_app.test_request_context('/import/providers.providers'):
        user = database.session.get(User, 1)
        g._cached_user = user
        g._cached_permissions = [P.providers_manage]
        session['user_id'] = user.id
        session['credential_stamp'] = credential_stamp(user)
        from templates.auth.login_sessions import issue_session
        issue_session(session["user_id"], session)
        database.session.commit()
        session['current_org_id'] = 1
        file = BytesIO()
        pd.DataFrame([{
            'name': 'Провайдер из Excel', 'service_type': 'Интернет',
            'object_location': 'Офис', 'city': 'Москва', 'organization_id': None,
        }]).to_excel(file, index=False)
        file.seek(0)
        success, _ = import_from_excel(file, 'providers.providers')
        assert success
        assert Provider.query.filter_by(name='Провайдер из Excel').one().organization_id == 1

def test_organization_parent_mutations_are_scoped(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    payload = {'name': 'Synthetic', 'inn': '1234567890', 'email': 'sample@example.test'}
    assert client.post('/add_organization', data={**payload, 'parent_id': '2'}).status_code == 404
    assert client.post('/add_organization', data=payload).status_code == 403
    assert client.post('/add_organization', data={**payload, 'parent_id': 'junk'}).status_code == 400
    assert client.post('/add_organization', data={**payload, 'parent_id': '1'}).status_code == 302
    with provider_scope_app.app_context():
        child_id = Organization.query.filter_by(name='Synthetic').one().id
    assert client.post('/edit_organization/1', data={**payload, 'parent_id': str(child_id)}).status_code == 403
    assert client.post(f'/edit_organization/{child_id}', data={**payload, 'parent_id': ''}).status_code == 403
    assert client.post(f'/edit_organization/{child_id}', data={**payload, 'parent_id': str(child_id)}).status_code == 400
    assert client.post(f'/edit_organization/{child_id}', data={**payload, 'parent_id': '2'}).status_code == 404
    assert client.post('/edit_organization/1', data={**payload, 'name': 'Renamed'}).status_code == 302
    with provider_scope_app.app_context():
        assert database.session.get(Organization, 1).parent_id == 10
        assert database.session.get(Organization, child_id).parent_id == 1
    page = client.get('/hierarchy')
    assert 'Renamed' in page.text and 'Synthetic' in page.text
    assert 'Головная организация' not in page.text
    assert 'Головная организация' not in client.get('/organizations').text


def test_switch_requires_post_csrf_and_visible_organization(provider_scope_app):
    client = provider_client(provider_scope_app, 1)
    with client.session_transaction() as state:
        state['browser_csrf_token'] = 'test-token'
    assert client.get('/switch/all').status_code == 405
    assert client.post('/switch/1').status_code == 403
    assert client.post('/switch/2', data={'csrf_token': 'test-token'}).status_code == 403
    assert client.post('/switch/all', data={'csrf_token': 'test-token'}).status_code == 403
    response = client.post('/switch/1', data={'csrf_token': 'test-token', 'next': '/organizations'})
    assert response.status_code == 302 and response.location == '/organizations'
    response = client.post('/switch/1', data={'csrf_token': 'test-token', 'next': '/%2fother.example'})
    assert response.status_code == 302 and response.location == '/'
    with client.session_transaction() as state:
        assert state['current_org_id'] == 1


def test_global_manager_cannot_create_cycle_or_self_parent(provider_scope_app):
    with provider_scope_app.app_context():
        role = Role(None, 'Global org manager', permissions={
            P.organizations_read, P.organizations_manage, P.organizations_manage_all,
        })
        save_role(role, db=database.session)
        database.session.add(UserRole(user_id=4, role_id=role.id))
        database.session.get(Organization, 2).parent_id = 1
        database.session.commit()
    client = provider_client(provider_scope_app, 4)
    payload = {'name': 'Cycle attempt', 'inn': '1234567890', 'email': 'sample@example.test'}
    assert client.post('/edit_organization/1', data={**payload, 'parent_id': '2'}).status_code == 400
    assert client.post('/edit_organization/1', data={**payload, 'parent_id': '1'}).status_code == 400
    with provider_scope_app.app_context():
        assert database.session.get(Organization, 1).parent_id == 10
        assert database.session.get(Organization, 2).parent_id == 1
    assert client.post('/edit_organization/2', data={**payload, 'parent_id': '10'}).status_code == 302


def test_activity_report_uses_organization_at_event(provider_scope_app):
    from models import AuditEvent, Log
    with provider_scope_app.app_context():
        # User 1 worked in org 2 before moving to 1; old logs contain no org.
        database.session.add_all([
            Log(user='akhmarova', action='HISTORICAL_PRIVATE_DETAIL'),
            AuditEvent(actor='akhmarova', actor_id=1, organization_id=2,
                       resource='accounts', action='FOREIGN_ACTION', record_id=1),
            AuditEvent(actor='akhmarova', actor_id=1, organization_id=1,
                       resource='accounts', action='LOCAL_ACTION', record_id=1),
        ])
        database.session.commit()
    client = provider_client(provider_scope_app, 1)
    result = client.get('/reports/activity')
    assert result.status_code == 200 and 'LOCAL_ACTION' in result.text
    assert 'HISTORICAL_PRIVATE_DETAIL' not in result.text and 'FOREIGN_ACTION' not in result.text
