from pathlib import Path

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader

from models import (
    SITE_LINKS,
    Device,
    Document,
    DocumentApprovalRoute,
    DocumentApprovalStep,
    GuestWifi,
    ModuleSettings,
    Organization,
    Provider,
    Site,
    SoftwareCube,
    Todo,
    User,
    UserRole,
    db,
)
from templates.auth.session_security import credential_stamp
from templates.base.database_helper import db as database
from templates.cubes.cubes import bluprint_cubes_routes
from templates.devices.devices import bluprint_devices_routes
from templates.documents.documents import bluprint_documents
from templates.guest_wifi.guest_wify import bluprint_guest_wifi_routes
from templates.organizations.organizations import bluprint_organizations_routes
from templates.providers.providers import bluprint_provider_routes
from templates.roles.database_roles import save_role
from templates.roles.permissions import Permissions as P
from templates.roles.permissions import Role
from templates.search.routes import search_bp
from templates.todo.todo import bluprint_todo_routes


@pytest.fixture()
def global_search_app():
    app = Flask('global-search-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}),
        app.jinja_loader,
    ])
    app.register_blueprint(search_bp)
    app.register_blueprint(bluprint_devices_routes)
    app.register_blueprint(bluprint_documents)
    app.register_blueprint(bluprint_organizations_routes)
    app.register_blueprint(bluprint_provider_routes)
    app.register_blueprint(bluprint_cubes_routes)
    app.register_blueprint(bluprint_guest_wifi_routes)
    app.register_blueprint(bluprint_todo_routes)
    app.add_url_rule('/export/<data_type>', endpoint='export_data', view_func=lambda data_type: '')
    app.add_url_rule('/import/<data_type>', endpoint='import_data', view_func=lambda data_type: '')
    app.add_url_rule('/sites/<site_id>', endpoint='sites.detail', view_func=lambda site_id: '')
    database.init_app(app)
    with app.app_context():
        database.create_all()
        database.session.add_all([
            Organization(id=1, name='Организация А'),
            Organization(id=2, name='Организация Б'),
            User(id=1, username='operator', password_hash='unused', organization_id=1),
            User(id=2, username='devices-only', password_hash='unused', organization_id=1),
        ])
        role = Role(None, 'Search readers', permissions={P.devices_read, P.providers_read})
        device_role = Role(None, 'Device search reader', permissions={P.devices_read})
        save_role(role, db=database.session, commit=False)
        save_role(device_role, db=database.session, commit=False)
        database.session.flush()
        database.session.add_all([
            UserRole(user_id=1, role_id=role.id),
            UserRole(user_id=2, role_id=device_role.id),
            Device(name='Маршрутизатор Альфа', type='Роутер', location='Офис',
                   organization_id=1),
            Device(name='Маршрутизатор Бета', type='Роутер', location='Офис',
                   organization_id=2),
            Provider(name='Провайдер Альфа', service_type='Интернет',
                     object_location='Офис', city='Москва', organization_id=1),
            Provider(name='Провайдер Бета', service_type='Интернет',
                     object_location='Офис', city='Москва', organization_id=2),
        ])
        database.session.commit()
    yield app
    with app.app_context():
        database.session.remove()
        database.drop_all()


def search_client(app, user_id):
    client = app.test_client()
    with app.app_context():
        user = database.session.get(User, user_id)
        stamp = credential_stamp(user)
    with client.session_transaction() as session:
        session.update(user_id=user_id, credential_stamp=stamp, current_org_id=user.organization_id)
        from auth_fixture import fixture_login
        fixture_login(client, session)
    return client


def test_global_search_returns_only_authorized_organization_results(global_search_app):
    response = search_client(global_search_app, 1).get('/search/?q=Альфа')
    assert response.status_code == 200
    assert 'Маршрутизатор Альфа' in response.text
    assert 'Провайдер Альфа' in response.text
    assert 'Бета' not in response.text
    assert '/devices?q=' in response.text
    assert '/provider_search?q=' in response.text


def test_global_search_only_queries_modules_user_can_access(global_search_app):
    response = search_client(global_search_app, 2).get('/search/?q=Альфа')
    assert response.status_code == 200
    assert 'Маршрутизатор Альфа' in response.text
    assert 'Провайдер Альфа' not in response.text


def test_global_search_requires_at_least_one_search_permission(global_search_app):
    client = global_search_app.test_client()
    response = client.get('/search/?q=Альфа')
    assert response.status_code == 403


def test_global_search_escapes_user_supplied_query(global_search_app):
    response = search_client(global_search_app, 1).get('/search/?q=%3Cscript%3Ealert(1)%3C/script%3E')
    assert response.status_code == 200
    assert '<script>alert(1)</script>' not in response.text


def test_help_endpoint_mapping_covers_recent_user_modules():
    from templates.help.help_data import (
        ENDPOINT_TO_HELP,
        HELP_CONTENT,
        get_help_for_endpoint,
    )

    expected = {
        'chat.chat_page': 'chat',
        'documents.index': 'documents',
        'time_tracking.index': 'time_tracking',
        'global_search.index': 'search',
        'expenses.report': 'expenses',
        'kkm.index': 'kkm',
    }
    for endpoint, key in expected.items():
        assert get_help_for_endpoint(endpoint) == key
        assert key in HELP_CONTENT

    assert get_help_for_endpoint('network_scan.graph_list') == 'network_graph'
    assert get_help_for_endpoint('security_scan.whitelist') == 'security_scan'
    assert 'network_graph' in HELP_CONTENT
    assert set(ENDPOINT_TO_HELP.values()) <= set(HELP_CONTENT)
    for endpoint in ENDPOINT_TO_HELP:
        assert list(ENDPOINT_TO_HELP).count(endpoint) == 1


def test_help_index_has_no_debug_dump_and_accurate_empty_state():
    template = Path(__file__).resolve().parents[1] / 'templates' / 'help' / 'index.html'
    source = template.read_text()
    assert 'DEBUG:' not in source
    assert 'session.get(' not in source
    assert 'подразделов' in source
    assert 'python -c' not in source

def test_extra_sections_require_read_permission_scope_and_enabled_module(global_search_app):
    app = global_search_app
    with app.app_context():
        role = Role(None, 'Extra readers', permissions={P.todo_read, P.guest_wifi_read, P.cubes_read})
        save_role(role, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=role.id))
        for oid in (1, 2):
            db.session.add_all([
                SoftwareCube(name=f'Программа Test{oid}', organization_id=oid, license_key='secret-key',
                             software_type='Office', license_type='Team', object_location='Офис'),
                GuestWifi(ssid=f'WiFi Test{oid}', organization_id=oid, city='Офис', password='secret-pass'),
                Todo(title=f'Задача Test{oid}', organization_id=oid, is_completed=True),
            ])
        Device.query.filter_by(organization_id=1).one().mac_address = 'A0-B1-C2-D3-E4-F5'
        db.session.commit()
    client = search_client(app, 1)
    html = client.get('/search/?q=Test').text
    for name in ('Программа', 'WiFi', 'Задача'):
        assert f'{name} Test1' in html and f'{name} Test2' not in html
    assert 'secret' not in html and 'show_completed=true' in html
    assert 'Test1</strong>' not in search_client(app, 2).get('/search/?q=Test').text
    assert 'Маршрутизатор Альфа' in client.get('/search/?q=a0b1c2d3e4f5').text
    assert 'Не указана' in client.get('/cube_search?q=Test').text
    assert 'WiFi Test1' in client.get('/guest_wifi_search?q=Test').text
    with app.app_context():
        db.session.add(ModuleSettings(module_key='todo', display_name='Задачи', is_enabled=False))
        db.session.commit()
    assert 'Задача Test1' not in client.get('/search/?q=Test').text


def test_module_registry_keys_are_unique():
    from templates.base.module_registry import MODULES
    assert len({m['key'] for m in MODULES}) == len(MODULES)


def test_dashboard_reminders_filter_by_date_scope_and_enabled_module(global_search_app):
    from datetime import date, timedelta

    from flask import render_template

    from templates.dashboard.reminders import dashboard_reminders
    from templates.dashboard.scope import dashboard_module_access

    today = date(2026, 12, 22)
    with global_search_app.test_request_context():
        from flask import session
        session.update(user_id=1, credential_stamp=credential_stamp(db.session.get(User, 1)))
        from templates.auth.login_sessions import issue_session
        issue_session(session["user_id"], session)
        db.session.commit()
        Provider.query.filter_by(organization_id=1).one().payment_date = today
        db.session.add_all([
            Todo(title='Срочно', due_date=today - timedelta(days=1), organization_id=1),
            Todo(title='Готово', due_date=today, is_completed=True, organization_id=1),
            Todo(title='Чужой отчёт', due_date=today, organization_id=2),
            Todo(title='Позже', due_date=today + timedelta(days=31), organization_id=1),
            GuestWifi(ssid='Сеть', city='Москва', renewal_date='23.12.2026', organization_id=1),
            GuestWifi(ssid='Архив', city='Москва', renewal_date='нет даты', organization_id=1),
            SoftwareCube(name='Сервис', organization_id=1, software_type='Office', license_type='Team',
                         object_location='Офис', renewal_date=today + timedelta(days=30)),
        ])
        db.session.commit()
        permissions = {P.todo_read, P.providers_read, P.guest_wifi_read, P.cubes_read}
        reminders = dashboard_reminders(dashboard_module_access(permissions), [1], today)
        assert [r['title'] for r in reminders['items']] == ['Срочно', 'Провайдер Альфа', 'Сеть', 'Сервис']
        assert (reminders['past'], reminders['today'], reminders['upcoming']) == (1, 1, 2)
        html = render_template('dashboard/reminders.html', reminders=reminders, today=today)
        assert '/todo?q=' in html and 'Срок прошёл' in html and 'Чужой отчёт' not in html
        db.session.add(ModuleSettings(module_key='todo', display_name='Задачи', is_enabled=False))
        db.session.commit()
        assert dashboard_reminders(dashboard_module_access({P.todo_read}), [1], today) is None
        assert dashboard_reminders(dashboard_module_access(permissions), [], today) is None


def test_documents_and_organizations_reuse_destination_permissions(global_search_app):
    app = global_search_app
    with app.app_context():
        role = Role(None, 'Document and organization reader', permissions={P.documents_read, P.organizations_read})
        approval = Role(None, 'Only assigned documents', permissions={P.documents_approve})
        observer = Role(None, 'Observer only', permissions={P.organizations_observe_all})
        for item in (role, approval, observer):
            save_role(item, db=db.session, commit=False)
        db.session.flush()
        db.session.add_all([UserRole(user_id=1, role_id=role.id),
                            User(id=3, username='approver', password_hash='unused', organization_id=1),
                            User(id=4, username='observer', password_hash='unused', organization_id=1),
                            UserRole(user_id=3, role_id=approval.id), UserRole(user_id=4, role_id=observer.id),
                            Document(id=1, title='Fixture assigned', document_number='R-001', author_id=1, organization_id=1),
                            Document(id=2, title='Fixture local unassigned', author_id=1, organization_id=1),
                            Document(id=3, title='Fixture foreign confidential', author_id=1, organization_id=2)])
        db.session.flush()
        db.session.add(DocumentApprovalRoute(id=1, document_id=1, created_by=1))
        db.session.flush()
        db.session.add(DocumentApprovalStep(route_id=1, approver_id=3))
        db.session.get(Organization, 1).name = 'Fixture local company'
        db.session.get(Organization, 2).name = 'Fixture foreign company'
        db.session.commit()
    reader = search_client(app, 1)
    html = reader.get('/search/?q=Fixture').text
    assert 'Fixture assigned' in html and 'Fixture local unassigned' in html and 'Fixture local company' in html
    assert 'Fixture foreign' not in html and '/documents/view/1' in html
    assert 'Fixture assigned' in reader.get('/search/?q=R-001&section=documents').text
    assert 'Fixture assigned' in reader.get('/documents/view/1').text
    approver = search_client(app, 3)
    html = approver.get('/search/?q=Fixture').text
    assert 'Fixture assigned' in html and 'Fixture local unassigned' not in html and 'Fixture local company</strong>' not in html
    assert approver.get('/search/?q=Fixture&section=organizations').status_code == 403
    assert approver.get('/documents/view/2').status_code == 404
    assert search_client(app, 4).get('/search/?q=Fixture').status_code == 403
    assert search_client(app, 2).get('/search/?q=Fixture&section=documents').status_code == 403
    with app.app_context():
        db.session.add(ModuleSettings(module_key='documents', display_name='Документы', is_enabled=False))
        db.session.commit()
    assert 'Fixture assigned' not in reader.get('/search/?q=Fixture').text
    assert reader.get('/search/?q=Fixture&section=documents').status_code == 403


def test_search_pagination_is_bounded_stable_and_literal(global_search_app):
    app = global_search_app
    with app.app_context():
        for i in range(65):
            db.session.add(Device(name=f'Fixture Device{i:02}', type='PC', location='Desk', organization_id=1))
        db.session.add_all([Device(name='Fixture 100% done', type='PC', location='Desk', organization_id=1),
                            Device(name='Fixture 100X done', type='PC', location='Desk', organization_id=1)])
        db.session.commit()
    client = search_client(app, 1)
    def page(number):
        return client.get(f'/search/?q=Fixture+Device&section=devices&page={number}')
    first, second, third = (page(i) for i in (1, 2, 3))
    assert all(r.status_code == 200 for r in (first, second, third))
    for i, body in enumerate((first.text, second.text, third.text)):
        start = i * 30
        for number in range(65):
            assert (f'Fixture Device{number:02}</strong>' in body) == (start <= number < start+30)
    assert '/devices/' in first.text and '/card' in first.text
    assert 'Показано совпадений: 5' in third.text and 'Далее →' not in third.text
    for params in ('page=9999999999', 'page=0', 'page=2', 'section=devices&page=51', 'section=devices&page=no'):
        assert client.get('/search/?q=Fixture&'+params).status_code == 400
    result = client.get('/search/?q=100%25&section=devices').text
    assert 'Fixture 100% done' in result and 'Fixture 100X done' not in result


def test_reminders_bound_visible_sample_but_keep_exact_counts(global_search_app):
    from datetime import date, timedelta

    from templates.dashboard.reminders import REMINDER_LIMIT, dashboard_reminders
    from templates.dashboard.scope import dashboard_module_access

    app = global_search_app
    day = date(2026, 12, 22)
    with app.app_context():
        db.session.add_all(Todo(title=f'Reminder {i:03}', organization_id=1, due_date=day + timedelta(days=i % 2))
                           for i in range(150))
        db.session.add(Todo(title='Foreign Reminder', organization_id=2, due_date=day))
        db.session.commit()
    client = search_client(app, 1)
    with client.session_transaction() as state:
        saved = dict(state)
    with app.test_request_context():
        from flask import session
        session.update(saved)
        access = dashboard_module_access({P.todo_read})
        result = dashboard_reminders(access, [1], day)
        assert (result['total'], result['today'], result['upcoming']) == (150, 75, 75)
        assert len(result['items']) == REMINDER_LIMIT and result['view_total'] == 150
        result = dashboard_reminders(access, [1], day, 'upcoming')
        assert result['view_total'] == 75 and len(result['items']) == REMINDER_LIMIT
        assert all(item['due'] == day + timedelta(days=1) for item in result['items'])


def test_global_device_search_matches_same_active_site_as_device_list(global_search_app):
    app = global_search_app
    with app.app_context():
        role = Role(None, 'Site-aware search', permissions={P.sites_read})
        save_role(role, db=database.session, commit=False)
        database.session.flush()
        database.session.add(UserRole(user_id=1, role_id=role.id))
        database.session.add_all([
            Site(id=10, name='Площадка Синтетическая', city='Магнитогорск', address='Набережная 123', organization_id=1),
            Site(id=20, name='Площадка Синтетическая', city='Магнитогорск', address='Набережная 123', organization_id=2),
        ])
        database.session.flush()
        local = Device.query.filter_by(organization_id=1).one()
        other = Device.query.filter_by(organization_id=2).one()
        table = SITE_LINKS['devices']
        database.session.execute(table.insert(), [
            {'site_id': 10, 'resource_id': local.id},
            {'site_id': 20, 'resource_id': other.id},
            {'site_id': 20, 'resource_id': local.id},
        ])
        database.session.commit()
    scoped, reader = search_client(app, 1), search_client(app, 2)
    for term in ('Синтетическая', 'Магнитогорск', 'Набережная'):
        response = scoped.get('/search/', query_string={'q': term, 'section': 'devices'})
        assert response.status_code == 200 and 'Маршрутизатор Альфа' in response.text
        assert 'Маршрутизатор Бета' not in response.text
        assert 'Маршрутизатор Альфа' in scoped.get('/devices', query_string={'q': term}).text
        assert 'Маршрутизатор Альфа' not in reader.get('/search/', query_string={'q': term, 'section': 'devices'}).text
    with scoped.session_transaction() as state:
        state['current_org_id'] = 'all'
    assert scoped.get('/search/?q=Альфа&section=devices').status_code == 403
