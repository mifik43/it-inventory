from pathlib import Path

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader

from models import (
    HelpBlock,
    HelpSection,
    ModuleSettings,
    Organization,
    Permission,
    Role,
    User,
    UserRole,
    db,
)
from templates.auth.session_security import credential_stamp, enforce_browser_security
from templates.base.module_registry import MODULES
from templates.help.help_access import TOPICS
from templates.help.help_data import (
    ENDPOINT_TO_HELP,
    HELP_CONTENT,
    get_help_for_endpoint,
    init_help_db,
)
from templates.help.help_routes import bluprint_help_routes
from templates.helpdesk.applicant import enforce_applicant_scope
from templates.roles.database_roles import create_roles_tables


@pytest.fixture
def help_app(tmp_path):
    app = Flask('help-fixture', root_path=str(Path(__file__).resolve().parents[1]), instance_path=str(tmp_path))
    app.config.update(TESTING=True, SECRET_KEY='test-help', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block title %}{% endblock %}{% block content %}{% endblock %}{% block scripts %}{% endblock %}'}),
        app.jinja_loader,
    ])
    app.register_blueprint(bluprint_help_routes)
    app.before_request(enforce_browser_security)
    app.before_request(enforce_applicant_scope)
    # The contextual API and quick links check whether a route actually exists.
    # No production marketing account, token or task is accessed.
    for endpoint, path in [
        ('index', '/'), ('publication.index', '/social/publications/'), ('publication.platform_catalog', '/social/publications/catalog'),
        ('publication.accounts', '/social/publications/accounts'), ('marketing.content_create', '/social/marketing/new'),
        ('marketing_media.index', '/social/media/'), ('marketing_analytics.index', '/social/analytics/'),
        ('network_scan.graph_list', '/network_graph'), ('network_scan.network_scan', '/network_scan'),
        ('devices.connections', '/devices/connections'), ('devices.connection_history', '/devices/connections/history'),
        ('helpdesk.statistics', '/helpdesk/statistics'), ('news.index', '/news/'),
    ]:
        app.add_url_rule(path, endpoint, lambda: 'fixture route', methods=['GET'])
    db.init_app(app)
    with app.app_context():
        db.create_all()
        create_roles_tables(db.session)
        for name, rights in [
            ('tech', ['devices_read']), ('publisher', ['social_publish']), ('analytics', ['social_analytics']),
            ('editor', ['social_read', 'help_manage']), ('rolemanager', ['roles_manage']),
            ('graph', ['network_graph_read']), ('reader', ['social_read']), ('applicant', ['helpdesk_submit']),
            ('account_admin', ['social_accounts_manage']), ('support', ['helpdesk_manage']),
        ]:
            db.session.add(Role(name=name, permissions=Permission.query.filter(Permission.name.in_(rights)).all()))
        db.session.add(Organization(id=1, name='Synthetic organization'))
        db.session.flush()
        for uid, role in enumerate(['tech', 'publisher', 'analytics', 'editor', 'rolemanager',
                                     'graph', 'reader', 'applicant', 'account_admin', 'support'], start=1):
            db.session.add(User(id=uid, organization_id=1, username=f'user{uid}', password_hash='unused'))
            db.session.add(UserRole(user_id=uid, role_id=Role.query.filter_by(name=role).one().id))
        db.session.commit()
        assert init_help_db() == len(HELP_CONTENT)
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


def login(app, uid):
    client = app.test_client()
    client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
    with app.app_context():
        stamp = credential_stamp(db.session.get(User, uid))
    with client.session_transaction() as state:
        state.update(user_id=uid, credential_stamp=stamp, current_org_id=1, browser_csrf_token='test-csrf')
        from auth_fixture import fixture_login
        fixture_login(client, state)
    return client


def contextual(client, endpoint):
    return client.get('/help/api/for-endpoint', query_string={'endpoint': endpoint}).json


def edit_payload(**kwargs):
    return {
        'csrf_token': 'test-csrf', 'title': 'Локальная инструкция <svg onload=alert(1)>',
        'icon': 'bi-book', 'description': 'Описание для сотрудников',
        'block_title[]': ['Подраздел'], 'block_content[]': ['Особый ручной текст <script>alert(1)</script>'],
        **kwargs,
    }


def test_catalogue_covers_registered_modules_and_context_keys():
    assert set(TOPICS) == set(HELP_CONTENT)
    assert {module['key'] for module in MODULES} <= HELP_CONTENT.keys()
    for endpoint, key in {
        'news.index': 'news', 'network_scan.graph_list': 'network_graph',
        'devices.connections': 'remote_access', 'helpdesk.statistics': 'helpdesk_statistics',
        'publication.platform_catalog': 'publication', 'publication.queue': 'publication',
        'marketing.content_create': 'social', 'marketing_media.index': 'marketing_media',
        'marketing_analytics.index': 'marketing_analytics', 'db_monitoring.index': 'backup',
        'audit.index': 'audit', 'admin_settings.system_settings': 'admin_settings',
    }.items():
        assert get_help_for_endpoint(endpoint) == key
    assert set(ENDPOINT_TO_HELP.values()) <= HELP_CONTENT.keys()
    assert get_help_for_endpoint('not.a.blueprint') is None


def test_catalog_search_and_context_use_same_permission_policy(help_app):
    technician = login(help_app, 1)
    publisher = login(help_app, 2)
    analyst = login(help_app, 3)
    graph = login(help_app, 6)
    assert help_app.test_client().get('/help/').status_code == 401
    assert login(help_app, 8).get('/help/').status_code == 403  # applicant-only cabinet
    assert 'Единая карточка устройства' in technician.get('/help/').text
    assert 'центр публикаций и каталог площадок' not in technician.get('/help/?q=площадок').text
    assert technician.get('/help/section/publication').status_code == 404
    assert contextual(technician, 'publication.platform_catalog') == {'found': False}
    assert 'Медиатека' in publisher.get('/help/?q=макетов').text or 'медиатека' in publisher.get('/help/?q=макетов').text
    assert 'центр публикаций и каталог площадок' in publisher.get('/help/?q=webhook').text
    section = publisher.get('/help/section/publication')
    assert section.status_code == 200 and '/social/publications/catalog' in section.text
    data = contextual(publisher, 'publication.platform_catalog')
    assert data['found'] and data['key'] == 'publication'
    assert any(link['url'] == '/social/publications/catalog' for link in data['links'])
    assert not any(link['url'] == '/social/publications/accounts' for link in data['links'])
    assert not any(link['url'] == '/social/marketing/new' for link in data['links'])
    account_data = contextual(login(help_app, 9), 'publication.platform_catalog')
    assert any(link['url'] == '/social/publications/accounts' for link in account_data['links'])
    assert analyst.get('/help/section/marketing_analytics').status_code == 200
    assert analyst.get('/help/section/publication').status_code == 404
    assert contextual(analyst, 'marketing_analytics.index')['found']
    assert graph.get('/help/section/network_graph').status_code == 200
    assert graph.get('/help/section/network_scan').status_code == 404
    assert contextual(graph, 'network_scan.graph_list')['key'] == 'network_graph'
    assert contextual(graph, 'network_scan.nonexistent') == {'found': False}
    assert contextual(technician, 'devices.connections')['found']
    assert not any(link['url'].endswith('/history') for link in contextual(technician, 'devices.connections')['links'])
    assert contextual(login(help_app, 10), 'helpdesk.statistics')['found']


def test_disabled_modules_and_link_filters(help_app):
    publisher, tech = login(help_app, 2), login(help_app, 1)
    with help_app.app_context():
        db.session.add(ModuleSettings(module_key='social', display_name='Social', is_enabled=False))
        db.session.add(ModuleSettings(module_key='devices', display_name='Devices', is_enabled=False))
        db.session.commit()
    assert publisher.get('/help/section/publication').status_code == 404
    assert contextual(publisher, 'publication.platform_catalog') == {'found': False}
    assert 'центр публикаций и каталог площадок' not in publisher.get('/help/').text
    assert tech.get('/help/section/remote_access').status_code == 404
    with help_app.app_context():
        db.session.add(ModuleSettings(module_key='help', display_name='Help', is_enabled=False))
        db.session.commit()
    assert publisher.get('/help/').status_code == 404


def test_editor_authorization_csrf_validation_and_persistence(help_app):
    editor, reader, rolemanager = login(help_app, 4), login(help_app, 7), login(help_app, 5)
    path = '/help/admin/edit/publication'
    assert rolemanager.get('/help/admin/create').status_code == 403
    assert reader.get(path).status_code == 403
    assert reader.post(path, data=edit_payload()).status_code == 403
    assert editor.get(path).status_code == 200
    assert editor.get('/help/admin/edit/backup').status_code == 404
    assert editor.post(path, data=edit_payload(csrf_token='wrong')).status_code == 403
    assert editor.post(path, data=edit_payload(), headers={'Origin': 'http://other.example'}).status_code == 403
    assert editor.post(path, data=edit_payload(title='x'*201)).status_code == 400
    assert editor.post(path, data=edit_payload(icon='bi-x" onload=evil')).status_code == 400
    assert editor.post(path, data=edit_payload(**{'block_content[]': ['x', 'y']})).status_code == 400
    assert editor.post(path, data=edit_payload()).status_code == 302
    with help_app.app_context():
        section = HelpSection.query.filter_by(key='publication').one()
        assert section.updated_by == 4
        assert section.blocks.count() == 1
        assert init_help_db() == 0
        assert section.blocks.one().content.startswith('Особый ручной текст')
    html = reader.get('/help/section/publication').text
    assert 'Особый ручной текст' in html and '&lt;script&gt;' in html and '<script>alert(1)</script>' not in html
    assert reader.get('/help/?q=Особый+ручной+текст').text.count('Локальная инструкция') > 0
    assert editor.post('/help/admin/delete/publication', data={'csrf_token': 'test-csrf'}).status_code == 409
    assert editor.post('/help/admin/reset/publication', data={'csrf_token': 'test-csrf'}).status_code == 302
    with help_app.app_context():
        section = HelpSection.query.filter_by(key='publication').one()
        assert section.updated_by is None and section.title == HELP_CONTENT['publication']['title']
        assert section.blocks.count() == len(HELP_CONTENT['publication']['sections'])


def test_seed_updates_unmodified_and_custom_section_crud(help_app):
    editor = login(help_app, 4)
    with help_app.app_context():
        section = HelpSection.query.filter_by(key='publication').one()
        section.title = 'Obsolete built-in title'
        first = section.blocks.first()
        first.content = 'Obsolete built-in text'
        db.session.add(HelpBlock(section_id=section.id, order_index=99, title='Old', content='Old'))
        db.session.commit()
        assert init_help_db() == 0
        assert section.title == HELP_CONTENT['publication']['title']
        assert section.blocks.first().content == HELP_CONTENT['publication']['sections'][0]['content']
        assert section.blocks.count() == len(HELP_CONTENT['publication']['sections'])
        assert init_help_db() == 0
    create_path = '/help/admin/create'
    assert editor.post(create_path, data=edit_payload(key='publication')).status_code == 400
    assert editor.post(create_path, data=edit_payload(key='bad/path')).status_code == 400
    result = editor.post(create_path, data=edit_payload(key='internal_policy'))
    assert result.status_code == 302
    assert login(help_app, 1).get(result.location).status_code == 200
    with help_app.app_context():
        assert init_help_db() == 0
        assert HelpSection.query.filter_by(key='internal_policy').one().updated_by == 4
    form = editor.get('/help/admin/edit/internal_policy').text
    assert 'Удалить раздел' in form and 'Восстановить встроенную версию' not in form
    assert editor.post('/help/admin/delete/internal_policy', data={'csrf_token': 'test-csrf'}).status_code == 302
    assert login(help_app, 1).get(result.location).status_code == 404
