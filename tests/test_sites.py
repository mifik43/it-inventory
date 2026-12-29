from pathlib import Path
import time

import pytest
from flask import Flask, abort, request
from jinja2 import ChoiceLoader, DictLoader

from models import (Device, DeviceEquipment, GuestWifi, ModuleSettings, Organization, PasswordEntry,
                    PasswordFolder, Provider, Role, SITE_LINKS, Site, SoftwareCube, Todo,
                    User, UserRole, VaultReadEvent, db)
from templates.auth.session_security import credential_stamp, enforce_browser_security
from templates.base.module_registry import is_blueprint_enabled
from templates.cubes.cubes import bluprint_cubes_routes
from templates.devices.devices import bluprint_devices_routes
from templates.guest_wifi.guest_wify import bluprint_guest_wifi_routes
from templates.kkm.kkm_routes import bluprint_kkm
from templates.password_manager.routes import password_bp
from templates.providers.providers import bluprint_provider_routes
from templates.roles.database_roles import create_roles_tables
from templates.search.routes import search_bp
from templates.helpdesk.routes import helpdesk_bp
from templates.sites import resources
from templates.sites.routes import sites_bp
from templates.todo.todo import bluprint_todo_routes


@pytest.fixture
def app(monkeypatch):
    app = Flask('site-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader,
    ])
    for bp in (helpdesk_bp, sites_bp, bluprint_devices_routes, bluprint_provider_routes, bluprint_guest_wifi_routes,
               bluprint_cubes_routes, bluprint_todo_routes, bluprint_kkm, password_bp, search_bp):
        app.register_blueprint(bp)
    app.add_url_rule('/export/<data_type>', endpoint='export_data', view_func=lambda data_type: '')
    app.add_url_rule('/import/<data_type>', endpoint='import_data', view_func=lambda data_type: '')
    app.before_request(enforce_browser_security)

    @app.before_request
    def modules():
        if not is_blueprint_enabled(request.blueprint):
            abort(404)

    db.init_app(app)
    with app.app_context():
        db.create_all()
        create_roles_tables(db.session)
        for oid in (1, 2):
            db.session.add_all([
                Organization(id=oid, name=f'Company{oid}'),
                Site(id=oid, name=f'Office{oid}', organization_id=oid),
                User(id=oid, username=f'user{oid}', password_hash='unused', organization_id=oid),
                Device(id=oid, name=f'Router{oid}', organization_id=oid, type='router', location='Desk'),
                Provider(id=oid, name=f'ISP{oid}', service_type='WAN', object_location='Office',
                         organization_id=oid, lk_password_encrypted='provider-secret'),
                GuestWifi(id=oid, city='City', ssid=f'WiFi{oid}', organization_id=oid, password='wifi-secret'),
                SoftwareCube(id=oid, name=f'App{oid}', organization_id=oid, software_type='Office',
                             object_location='Office', license_type='Team', license_key='license-secret'),
                Todo(id=oid, title=f'Issue{oid}', organization_id=oid),
                PasswordFolder(id=oid, name=f'Folder{oid}', organization_id=oid),
                PasswordEntry(id=oid, name=f'Vault{oid}', folder_id=oid, created_by=oid,
                              username='login-secret', password_encrypted='vault-secret'),
            ])
        db.session.add(User(id=3, username='reader', password_hash='unused', organization_id=1))
        db.session.add(User(id=4, username='unassigned', password_hash='unused'))
        db.session.flush()
        for uid, name in [(1, 'SuperAdmin'), (2, 'Reader'), (3, 'Reader'), (4, 'Reader')]:
            db.session.add(UserRole(user_id=uid, role_id=Role.query.filter_by(name=name).one().id))
        db.session.commit()

    monkeypatch.setattr(resources, 'load_objects', lambda: [
        dict(id='store', city='City', name='POS A', host='test', password='kkm-secret'),
    ])
    monkeypatch.setattr(resources, 'STATUS_CACHE', {'store': {
        'timestamp': time.time(), 'data': {'online': True, 'host': 'test', 'devices': [
            dict(TypeDevice='Фискальный регистратор', KktNumber='KKT123', Status=2, Error='error-secret'),
        ]},
    }})
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


def login(app, uid=1, org=1):
    client = app.test_client()
    client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
    with app.app_context():
        stamp = credential_stamp(db.session.get(User, uid))
    with client.session_transaction() as state:
        state.update(user_id=uid, credential_stamp=stamp, current_org_id=org)
        from auth_fixture import fixture_login
        fixture_login(client, state)
    return client


def test_create_edit_archive_restore_and_search(app):
    client = login(app)
    assert client.get('/sites/new').status_code == 200
    data = dict(name='Branch', organization_id='1', city='Moscow', contact_person='Contact')
    assert client.post('/sites/new', data={**data, 'organization_id': 2}).status_code == 403
    response = client.post('/sites/new', data=data)
    assert response.status_code == 302
    path = response.location
    assert 'Contact' in client.get(path).text
    assert 'Branch' in client.get('/sites/?q=Contact').text
    assert f'href="{path}"' in client.get('/search/?q=Branch').text
    assert client.post('/sites/new', data=data).status_code == 200
    with app.app_context():
        assert Site.query.filter_by(name='Branch').count() == 1
    assert client.post(path+'/edit', data={**data, 'organization_id': 2}).status_code == 403
    assert client.post(path+'/edit', data={**data, 'name': 'Annex'}).status_code == 302
    assert 'Annex' in client.get(path).text
    assert client.get(path+'/archive').status_code == 405
    assert client.post(path+'/archive', data={'archived': 1}).status_code == 302
    assert 'Annex' not in client.get('/sites/').text
    assert 'Annex' in client.get('/sites/?archived=1').text
    assert 'Annex</strong>' not in client.get('/search/?q=Annex').text
    assert client.get(path+'/edit').status_code == 409
    assert client.post(path+'/archive', data={'archived': 0}).status_code == 302
    assert 'Annex' in client.get('/sites/').text


def test_scope_and_reader_controls(app):
    assert app.test_client().get('/sites/').status_code == 403
    client = login(app, 3)
    assert 'Office2' not in client.get('/sites/').text
    assert 'Office2' not in client.get('/search/?q=Office').text
    assert client.get('/sites/2').status_code == 404
    assert 'Привязать' not in client.get('/sites/1').text
    for path in ('/sites/new', '/sites/1/edit', '/sites/1/links/devices', '/sites/1/tasks/new'):
        assert client.get(path).status_code == 403
        assert client.post(path).status_code == 403
    assert login(app, 3, 'all').get('/sites/').status_code == 403
    assert 'Office1' not in login(app, 4, None).get('/sites/').text
    assert 'Office2' in login(app, 1, 'all').get('/sites/').text
    assert login(app, 1, 1).get('/sites/2').status_code == 404


@pytest.mark.parametrize('kind,name', [
    ('devices', 'Router'), ('providers', 'ISP'), ('cubes', 'App'), ('guest_wifi', 'WiFi'),
    ('todo', 'Issue'), ('password_manager', 'Vault'),
])
def test_link_visibility_and_unlink(app, kind, name):
    client = login(app, org='all')
    path = '/sites/1/links/' + kind
    picker = client.get(path).text
    assert name+'1' in picker and name+'2' not in picker and '-secret' not in picker
    assert client.post(path, data=dict(resource_id=2, action='link')).status_code == 404
    assert client.post(path, data=dict(resource_id=1, action='link')).status_code == 302
    assert name+'1' not in client.get(path).text
    page = client.get('/sites/1').text
    assert name+'1' in page and '-secret' not in page
    assert client.post(path, data=dict(resource_id=1, action='link')).status_code == 302
    with app.app_context():
        assert len(db.session.execute(SITE_LINKS[kind].select()).all()) == 1
    assert client.post(path, data=dict(resource_id=1, action='unlink')).status_code == 302
    assert name+'1' not in client.get('/sites/1').text
    assert name+'1' in client.get(path).text


def test_kkm_uses_only_cached_data_and_requires_global_scope(app):
    client = login(app)
    path = '/sites/1/links/kkm'
    assert 'POS A' in client.get(path).text
    assert client.post(path, data=dict(resource_id='store', action='link')).status_code == 302
    html = client.get('/sites/1').text
    assert 'На связи' in html and 'KKT123' in html and '-secret' not in html
    assert 'POS A' not in login(app, 3).get('/sites/1').text
    resources.STATUS_CACHE['store']['timestamp'] = 1
    assert 'Данные устарели' in client.get('/sites/1').text
    assert 'KKT123' not in client.get('/sites/1').text


def test_new_site_task_and_disabled_sources(app):
    client = login(app, org='all')
    path = '/sites/1/tasks/new'
    assert 'Company2' not in client.get(path).text
    assert client.post(path, data=dict(title='Bad', organization_id=2)).status_code == 403
    assert client.post(path, data=dict(title='Service request', priority='высокий')).status_code == 302
    assert 'Service request' in client.get('/sites/1').text
    assert 'Service request' not in client.get('/sites/2').text
    assert '/sites/1#todo' in client.get('/todo').text
    with app.app_context():
        assert Todo.query.filter_by(title='Service request').one().organization_id == 1
        db.session.add(ModuleSettings(module_key='todo', display_name='Задачи', is_enabled=False))
        db.session.commit()
    assert 'Service request' not in client.get('/sites/1').text
    assert client.post(path, data=dict(title='Forbidden')).status_code == 403
    assert client.get('/sites/1/links/todo').status_code == 403
    with app.app_context():
        db.session.add(ModuleSettings(module_key='sites', display_name='Объекты', is_enabled=False))
        db.session.commit()
    assert client.get('/sites/1').status_code == 404
    assert 'Office1' not in client.get('/search/?q=Office').text


def test_device_backlink_and_moved_device(app):
    client = login(app, org='all')
    client.post('/sites/1/links/devices', data=dict(resource_id=1, action='link'))
    assert 'Office1' in client.get('/devices').text
    with app.app_context():
        db.session.get(Device, 1).organization_id = 2
        db.session.commit()
    assert 'Office1' not in client.get('/devices').text
    assert 'Router1' not in client.get('/sites/1').text


def test_vault_checks_entry_access_again_when_opened(app):
    client = login(app)
    client.post('/sites/1/links/password_manager', data=dict(resource_id=1, action='link'))
    assert 'Vault1' in client.get('/sites/1').text
    with app.app_context():
        db.session.get(User, 1).organization_id = None
        db.session.get(PasswordEntry, 1).created_by = 3
        db.session.commit()
    assert 'Vault1' not in client.get('/sites/1').text


@pytest.fixture
def remote_site(app, monkeypatch):
    from cryptography.fernet import Fernet
    from templates.password_manager.crypto import encrypt_password

    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    app.config.update(GUACAMOLE_PUBLIC_URL='https://gateway.example/guacamole/',
                      GUACAMOLE_JSON_SECRET_KEY='01' * 16, REMOTE_DIAGNOSTIC_NETWORKS='192.0.2.0/24')
    with app.app_context():
        db.session.get(PasswordEntry, 1).password_encrypted = encrypt_password('vault-secret')
        db.session.get(Device, 1).ip_address = '192.0.2.1'
        db.session.execute(SITE_LINKS['devices'].insert().values(site_id=1, resource_id=1))
        db.session.add_all([
            DeviceEquipment(id=1, device_id=1, kind='SSH', name='Terminal', port=2222, entry_id=1),
            DeviceEquipment(id=2, device_id=1, kind='RDP', name='Desktop', address='pc.example', entry_id=1),
            DeviceEquipment(id=3, device_id=1, kind='SSH', name='Foreign', entry_id=2),
            DeviceEquipment(id=4, device_id=1, kind='VNC', name='Unlinked', entry_id=None),
            DeviceEquipment(id=5, device_id=1, kind='VNC', name='Invalid', address='bad address', entry_id=1),
            DeviceEquipment(id=6, device_id=2, kind='SSH', name='Offsite', address='other.example', entry_id=1),
        ])
        db.session.commit()
    return login(app, org='all')


def test_launch_from_passport_only_reads_vault_on_valid_post(app, remote_site):
    client = remote_site
    html = client.get('/sites/1').text
    assert html.count('Подключиться · ') == 2
    assert 'Terminal' in html and '192.0.2.1 · порт 2222' in html
    assert 'Desktop' in html and 'pc.example · порт 3389' in html
    assert all(value not in html for value in ('-secret', 'Foreign', 'Unlinked', 'Invalid', 'Offsite'))
    path = '/devices/1/equipment/1/connect'
    assert f'action="{path}"' in html and 'target="_blank"' in html
    with client.session_transaction() as state:
        token = state['equipment_connect_csrf']
    assert f'name="csrf_token" value="{token}"' in html
    assert client.post(path, data={'csrf_token': 'ошибка'}).status_code == 400
    with app.app_context():
        assert VaultReadEvent.query.count() == 0
    from tests.test_password_equipment import _launch_version
    response = client.post(path, data={'csrf_token': token, 'profile_version': _launch_version(html, 1, 1)})
    assert response.status_code == 303 and response.location.startswith('https://gateway.example/guacamole/#/client/')
    from tests.test_password_equipment import _parse_direct_guac_url
    name, _ = _parse_direct_guac_url(response.location)
    assert name == 'IT-000001 SSH #1'
    with app.app_context():
        assert VaultReadEvent.query.one().entry_id == 1


def test_passport_connection_rechecks_revoked_vault_access(app, remote_site):
    client = remote_site
    assert 'Terminal' in client.get('/sites/1').text
    with client.session_transaction() as state:
        token = state['equipment_connect_csrf']
    with app.app_context():
        db.session.get(User, 1).organization_id = None
        db.session.get(PasswordEntry, 1).created_by = 3
        db.session.commit()
    html = client.get('/sites/1').text
    assert 'Router1' in html and 'Terminal' not in html and '/connect"' not in html
    assert client.post('/devices/1/equipment/1/connect', data={'csrf_token': token}).status_code == 404
    with app.app_context():
        assert VaultReadEvent.query.count() == 0


@pytest.mark.parametrize('disabled', ['devices', 'password_manager', 'gateway', 'archived'])
def test_passport_hides_unavailable_connections(app, remote_site, disabled):
    with app.app_context():
        if disabled == 'gateway':
            app.config['GUACAMOLE_PUBLIC_URL'] = ''
        elif disabled == 'archived':
            db.session.get(Site, 1).archived = True
        else:
            db.session.add(ModuleSettings(module_key=disabled, display_name=disabled, is_enabled=False))
        db.session.commit()
    page = remote_site.get('/sites/1')
    assert page.status_code == 200 and 'Terminal' not in page.text and '/connect"' not in page.text


def test_site_permissions_upgrade_preserves_later_revocation():
    app = Flask('roles-upgrade')
    app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI='sqlite://')
    db.init_app(app)
    with app.app_context():
        db.create_all()
        admin, reader = Role(name='SuperAdmin'), Role(name='Reader')
        db.session.add_all([admin, reader])
        db.session.commit()
        create_roles_tables(db.session)
        assert {p.name for p in admin.permissions} == {'sites_read', 'sites_manage', 'helpdesk_submit', 'helpdesk_manage',
                                                     'warehouse_read', 'warehouse_manage',
                                                     'inventory_read', 'inventory_manage', 'audit_view',
                                                     'news_manage', 'news_publish_global', 'social_approve', 'social_publish', 'social_accounts_manage',
                                                     'social_analytics', 'social_analytics_manage', 'chat_access',
                                                     'organizations_observe_all', 'organizations_observe_children', 'helpdesk_observe',
                                                     'kkm_operate', 'kkm_networks_manage', 'todo_submit', 'todo_assigned_work', 'change_read', 'change_manage', 'change_approve', 'cmdb_read', 'cmdb_manage', 'recurring_tasks_read', 'recurring_tasks_manage', 'employee_lifecycle_read', 'employee_lifecycle_manage', 'employee_lifecycle_approve', 'itsm_knowledge_read', 'itsm_knowledge_manage', 'itsm_knowledge_approve', 'itsm_report_read', 'itsm_problem_read', 'itsm_problem_manage', 'itsm_problem_verify', 'service_catalog_manage'}
        assert {p.name for p in reader.permissions} == {'sites_read', 'warehouse_read', 'inventory_read', 'chat_access'}
        reader.permissions.clear()
        admin.permissions.remove(next(p for p in admin.permissions if p.name == 'audit_view'))
        admin.permissions.remove(next(p for p in admin.permissions if p.name == 'social_approve'))
        admin.permissions.remove(next(p for p in admin.permissions if p.name == 'organizations_observe_all'))
        admin.permissions.remove(next(p for p in admin.permissions if p.name == 'kkm_operate'))
        admin.permissions.remove(next(p for p in admin.permissions if p.name == 'kkm_networks_manage'))
        admin.permissions.remove(next(p for p in admin.permissions if p.name == 'todo_submit'))
        admin.permissions.remove(next(p for p in admin.permissions if p.name == 'itsm_problem_verify'))
        admin.permissions.remove(next(p for p in admin.permissions if p.name == 'service_catalog_manage'))
        db.session.commit()
        create_roles_tables(db.session)
        assert reader.permissions == []
        assert {'audit_view', 'social_approve', 'organizations_observe_all', 'kkm_operate', 'kkm_networks_manage', 'todo_submit', 'itsm_problem_verify', 'service_catalog_manage'}.isdisjoint({p.name for p in admin.permissions})


def test_separate_roles_do_not_share_site_management_permissions():
    from templates.roles.permissions import Permissions, Role as AppRole
    manager = AppRole(None, 'Manager')
    manager.add_permission(Permissions.sites_manage)
    assert not AppRole(None, 'Viewer').is_permission_granted(Permissions.sites_manage)


def test_passport_hides_launch_form_if_network_not_permitted(app, remote_site):
    app.config['REMOTE_DIAGNOSTIC_NETWORKS'] = ''
    response = remote_site.get('/sites/1')
    assert response.status_code == 200
    assert '/equipment/1/connect"' not in response.text
    assert 'Настройте разрешённые подсети организации.' in response.text


def test_matching_preview_confirm_and_stale(app, monkeypatch):
    import re
    from templates.sites import matching
    monkeypatch.setattr(matching, 'registry_location_metadata', lambda *args, **kwargs: [
        dict(id='store', city='City', name='Office1', address='A 10', legal_entity='Company1')])
    monkeypatch.setattr('templates.sites.routes.registry_location_metadata', matching.registry_location_metadata)
    with app.app_context():
        site = db.session.get(Site, 1)
        site.city, site.address = 'City', 'A 10'
        for pid in (1, 2):
            provider = db.session.get(Provider, pid)
            provider.city, provider.site = 'City', 'Office1'
        db.session.commit()
    client = login(app)
    path = '/sites/1/matching'
    response = client.get(path)
    assert response.status_code == 200 and 'ISP1' in response.text and 'ISP2' not in response.text
    assert '-secret' not in response.text and 'no-store' in response.headers['Cache-Control']
    tokens = re.findall(r'name="selection" value="([^"]+)"', response.text)
    with app.app_context():
        decoded = {matching.signer().loads(t)['kind']: t for t in tokens}
    with client.session_transaction() as state:
        csrf = state['browser_csrf_token']
    payload = dict(selection=decoded['providers'], confirmed='yes', csrf_token=csrf)
    assert login(app, 3).get(path).status_code == 403
    assert client.get('/sites/2/matching').status_code == 404
    assert client.post(path, data={**payload, 'csrf_token': 'bad'}).status_code == 403
    assert client.post(path, data={**payload, 'confirmed': ''}).status_code == 400
    with app.app_context():
        db.session.get(Provider, 1).site = 'Changed'
        db.session.get(Provider, 1).object_location = 'Changed'
        db.session.commit()
    assert client.post(path, data=payload).status_code == 409
    assert client.post(path, data={**payload, 'selection': decoded['kkm']}).status_code == 303
    with app.app_context():
        assert db.session.execute(SITE_LINKS['kkm'].select()).one().resource_id == 'store'
        assert db.session.execute(SITE_LINKS['providers'].select()).all() == []
        assert db.session.get(Provider, 1).organization_id == 1
        db.session.add(Site(name='Another', city='City', address='A 10', organization_id=1))
        db.session.commit()
    assert 'Возможные дубли паспортов' in client.get(path).text
    assert client.post(path, data={**payload, 'selection': decoded['kkm']}).status_code == 409


def test_site_document_acl(app):
    from models import Document
    from templates.documents.documents import bluprint_documents
    app.register_blueprint(bluprint_documents)
    with app.app_context():
        db.session.add_all([Document(id=1, title='Agreement1', organization_id=1, author_id=1),
                            Document(id=2, title='Agreement2', organization_id=2, author_id=2)])
        db.session.commit()
    client = login(app)
    path = '/sites/1/links/documents'
    response = client.get(path)
    assert response.status_code == 200
    assert 'Agreement1' in response.text and 'Agreement2' not in response.text
    assert client.post(path, data=dict(resource_id=2, action='link')).status_code == 404
    assert client.post(path, data=dict(resource_id=1, action='link')).status_code == 302
    page = client.get('/sites/1').text
    assert 'Agreement1' in page and 'Agreement2' not in page


def test_manager_report_scope_and_actual_zero(app, monkeypatch):
    from datetime import date, datetime, timedelta, timezone
    from models import InternalExpense, DeviceMonitor, DeviceOutage, Ticket
    from templates.sites import manager_report
    monkeypatch.setattr(manager_report, 'registry_location_metadata', lambda *args, **kwargs: [dict(id='store')])
    monkeypatch.setattr(manager_report, 'statistics', lambda period: ({'store': dict(total_points=3, downtime_sec=60)}, {}, {}))
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    with app.app_context():
        db.session.execute(SITE_LINKS['kkm'].insert().values(site_id=1, resource_id='store'))
        db.session.add_all([
            InternalExpense(organization_id=1, month=date(2026, 12, 1), category='telecom', amount_kopecks=10000,
                            description='private-description', created_by=1, request_key='cost1'),
            InternalExpense(organization_id=1, month=date(2026, 12, 1), category='telecom', amount_kopecks=-10000,
                            description='private-description', created_by=1, request_key='cost2'),
            DeviceMonitor(device_id=1, organization_id=1, token_hash='a'*64, timeout_minutes=5, last_signal=now),
            DeviceOutage(device_id=1, organization_id=1, started_at=now-timedelta(minutes=10),
                         ended_at=now-timedelta(minutes=5), reason='timeout'),
            Ticket(organization_id=1, title='Private ticket', description='Private ticket', priority='normal',
                   created_at=now-timedelta(days=1), updated_at=now, response_due_at=now-timedelta(hours=2),
                   resolution_due_at=now-timedelta(hours=1)),
        ])
        db.session.commit()
    client = login(app)
    path = '/sites/manager-report?month=2026-12&period=7d'
    response = client.get(path)
    assert response.status_code == 200, response.text
    assert 'Company1' in response.text and 'Company2' not in response.text
    assert '0,00 ₽' in response.text and '1.0 мин' in response.text
    assert '5.0 мин' in response.text and 'Нет измерений простоя интернет-канала' in response.text
    assert 'Открыто сейчас: 1' in response.text
    assert 'Private ticket' not in response.text and 'private-description' not in response.text
    response = login(app, org='all').get(path)
    assert 'Company2' in response.text and 'Нет данных за месяц' in response.text
    response = login(app, 3).get(path)
    assert response.status_code == 200 and 'Company2' not in response.text
    assert '0,00 ₽' not in response.text and 'Открыто сейчас' not in response.text
    assert client.get('/sites/manager-report?period=bad').status_code == 400


def test_provider_outage_journal_workflow(app):
    from datetime import datetime, timedelta, timezone
    from uuid import uuid4
    from models import ProviderOutage, AuditEvent
    client = login(app)
    path = '/sites/provider-outages'
    page = client.get(path)
    assert page.status_code == 200 and 'ISP1' in page.text and 'ISP2' not in page.text
    assert 'provider-secret' not in page.text and 'no-store' in page.headers['Cache-Control']
    with client.session_transaction() as state:
        csrf = state['browser_csrf_token']
    now = datetime.now(timezone.utc).replace(tzinfo=None, second=0, microsecond=0)
    payload = dict(csrf_token=csrf, request_key=str(uuid4()),
                   started_at=(now-timedelta(minutes=20)).isoformat(timespec='minutes'), cause='unknown')
    assert client.post(path+'/2/open', data=payload).status_code == 404
    assert client.post(path+'/1/open', data={**payload, 'csrf_token': 'bad'}).status_code == 403
    assert client.post(path+'/1/open', data={**payload, 'cause': 'provider_confirmed'}).status_code == 400
    assert login(app, 3).post(path+'/1/open', data=payload).status_code == 403
    assert client.post(path+'/1/open', data=payload).status_code == 303
    assert client.post(path+'/1/open', data=payload).status_code == 303
    assert client.post(path+'/1/open', data={**payload, 'request_key': str(uuid4())}).status_code == 409
    with app.app_context():
        row = ProviderOutage.query.one()
        oid = row.id
        assert row.ended_at is None and row.organization_id == 1
        assert AuditEvent.query.filter_by(resource='provider_outage').count() == 1
    close = dict(csrf_token=csrf, ended_at=(now-timedelta(minutes=5)).isoformat(timespec='minutes'),
                 cause='provider_confirmed', evidence='yes')
    foreign_client = login(app, org=2)
    assert foreign_client.get(path).status_code == 200
    with foreign_client.session_transaction() as state:
        foreign_csrf = state['browser_csrf_token']
    assert foreign_client.post(path+f'/{oid}/close', data={**close, 'csrf_token': foreign_csrf}).status_code == 404
    before = (now-timedelta(minutes=21)).isoformat(timespec='minutes')
    assert client.post(path+f'/{oid}/close', data={**close, 'ended_at': before}).status_code == 400
    assert client.post(path+f'/{oid}/close', data=close).status_code == 303
    assert client.post(path+f'/{oid}/close', data=close).status_code == 303
    with app.app_context():
        row = db.session.get(ProviderOutage, oid)
        assert row.cause == 'provider_confirmed'
        assert (row.ended_at-row.started_at).total_seconds() == 900
        assert AuditEvent.query.filter_by(resource='provider_outage').count() == 2
    report = client.get('/sites/manager-report').text
    assert '15.0 мин' in report and 'Причина подтверждена провайдером' in report
    assert '15.0 мин' not in login(app, 2, org=2).get('/sites/manager-report').text
    assert 'ISP1' not in login(app, 2, org=2).get(path).text
    assert 'Зарегистрировать недоступность' not in login(app, 3).get(path).text
    assert client.post(path+'/1/open', data={**payload, 'request_key': str(uuid4())}).status_code == 409
