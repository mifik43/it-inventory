"""The observation scope is independent of every normal CRUD authorization."""
import os
from datetime import datetime
from pathlib import Path

import pytest
from auth_fixture import fixture_login
from flask import Flask, abort, request
from jinja2 import ChoiceLoader, DictLoader
from sqlalchemy.engine import make_url

from models import (
    Article,
    Device,
    Document,
    DocumentVersion,
    GuestWifi,
    ModuleSettings,
    NewsPost,
    Organization,
    Permission,
    Provider,
    Role,
    SoftwareCube,
    Ticket,
    User,
    UserRole,
    db,
)
from templates.auth.session_security import credential_stamp, enforce_browser_security
from templates.base.module_registry import is_blueprint_enabled
from templates.devices.devices import bluprint_devices_routes
from templates.documents.documents import bluprint_documents
from templates.organizations.organizations import bluprint_organizations_routes
from templates.roles.database_roles import create_roles_tables
from templates.roles.roles_page import bluprint_roles_routes


@pytest.fixture
def observer_app(tmp_path):
    app = Flask('observer-test', root_path=str(Path(__file__).resolve().parents[1]),
                instance_path=str(tmp_path))
    # Optional integration run on a separately named loopback synthetic database.
    uri = os.environ.get('ORG_OBSERVER_TEST_DATABASE_URI', 'sqlite://')
    if uri != 'sqlite://':
        url = make_url(uri)
        assert (os.environ.get('ALLOW_DESTRUCTIVE_TEST_DB') == '1'
                and url.get_backend_name() == 'postgresql'
                and url.database == 'test_org_observer'
                and url.host in ('localhost', '127.0.0.1', '::1'))
    app.config.update(TESTING=True, SECRET_KEY='test-only', PUBLIC_ORIGIN='http://localhost',
                      SQLALCHEMY_DATABASE_URI=uri)
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader,
    ])
    for blueprint in (bluprint_organizations_routes, bluprint_devices_routes, bluprint_documents, bluprint_roles_routes):
        app.register_blueprint(blueprint)
    app.add_url_rule('/', endpoint='index', view_func=lambda: '')
    app.before_request(enforce_browser_security)

    @app.before_request
    def modules():
        if not is_blueprint_enabled(request.blueprint):
            abort(404)

    db.init_app(app)
    with app.app_context():
        db.drop_all()
        db.create_all()
        create_roles_tables(db.session)
        role_rights = {
            'ChildObserver': ['organizations_observe_children', 'devices_read', 'documents_read',
                              'providers_read', 'guest_wifi_read', 'cubes_read', 'articles_read', 'helpdesk_observe'],
            'AllObserver': ['organizations_observe_all', 'devices_read', 'documents_read'],
            'OrdinaryReader': ['devices_read', 'documents_read', 'organizations_read_all', 'organizations_read_children'],
            # Even a manager of their own organization who can observe more cannot write outside their normal scope.
            'LocalManagerObserver': ['organizations_observe_all', 'devices_read', 'devices_manage',
                                     'documents_read', 'documents_manage', 'organizations_manage',
                                     'organizations_read'],
            'ScopeOnly': ['organizations_observe_all'],
            'GlobalRoleManager': ['roles_read', 'roles_manage', 'organizations_manage_all'],
        }
        for name, rights in role_rights.items():
            db.session.add(Role(name=name, permissions=Permission.query.filter(Permission.name.in_(rights)).all()))
        db.session.add_all([
            Organization(id=1, name='Root-A'),
            Organization(id=2, name='Child-B', parent_id=1),
            Organization(id=3, name='Unrelated-C'),
            Organization(id=4, name='Grandchild-D', parent_id=2),
        ])
        db.session.flush()
        for uid, name in enumerate(role_rights, 1):
            db.session.add(User(id=uid, organization_id=1, username=f'user-{uid}', password_hash='unused', is_active=True))
            db.session.add(UserRole(user_id=uid, role_id=Role.query.filter_by(name=name).one().id))
        db.session.add(User(id=10, username='unassigned', password_hash='unused', is_active=True))
        db.session.add(UserRole(user_id=10, role_id=Role.query.filter_by(name='ChildObserver').one().id))
        db.session.commit()

        now = datetime.now()
        for oid in (1, 2, 3, 4):
            db.session.add_all([
                Device(id=oid, name=f'Device-{oid}', type='router', location='Desk', organization_id=oid),
                Document(id=oid, title=f'Document-{oid}', organization_id=oid, author_id=1),
                NewsPost(id=oid, title=f'Published-{oid}', body=f'News content {oid}', author_name='Tester',
                         organization_id=oid, published_at=now),
                Article(id=oid, title=f'Published article-{oid}', content='text', organization_id=oid,
                        author_id=1, is_published=True),
            ])
        db.session.add_all([
            Device(id=5, name='UNASSIGNED', type='router', location='Desk'),
            Document(id=5, title='UNASSIGNED DOC', author_id=1),
            Provider(name='ISP-B', service_type='WAN', object_location='Office', organization_id=2,
                     lk_login='PRIVATE LOGIN', lk_password_encrypted='PRIVATE PASSWORD'),
            GuestWifi(city='Moscow', ssid='Guest-B', organization_id=2, password='PRIVATE WIFI'),
            SoftwareCube(name='Software-B', software_type='Office', license_type='Team', object_location='Office',
                         organization_id=2, license_key='PRIVATE LICENSE'),
            Ticket(organization_id=2, title='Ticket-B', description='PRIVATE DISCUSSION', priority='normal',
                   status='new', created_at=now, updated_at=now, response_due_at=now),
            NewsPost(id=5, title='UNPUBLISHED NEWS', body='draft', author_name='Tester', organization_id=2),
            Article(id=5, title='UNPUBLISHED ARTICLE', content='draft', organization_id=2, author_id=1, is_published=False),
        ])
        db.session.flush()
        path = tmp_path / 'documents'
        path.mkdir()
        (path / 'doc-b.pdf').write_bytes(b'synthetic PDF B')
        (path / 'doc-c.pdf').write_bytes(b'synthetic PDF C')
        db.session.add_all([
            DocumentVersion(id=21, document_id=2, filename='B.pdf', filepath='documents/doc-b.pdf', uploaded_by=1),
            DocumentVersion(id=31, document_id=3, filename='C.pdf', filepath='documents/doc-c.pdf', uploaded_by=1),
            DocumentVersion(id=22, document_id=2, filename='outside.pdf', filepath='../secret.txt', uploaded_by=1),
        ])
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


def test_child_observation_and_secret_projection(observer_app):
    client = login(observer_app, 1)
    listing = client.get('/organizations/observe')
    assert listing.status_code == 200 and 'Root-A' in listing.text and 'Child-B' in listing.text
    assert 'Grandchild-D' in listing.text and 'Unrelated-C' not in listing.text
    overview = client.get('/organizations/observe/2?section=devices')
    assert overview.status_code == 200 and 'Device-2' in overview.text
    assert 'Device-1' not in overview.text and 'Device-3' not in overview.text and 'UNASSIGNED' not in overview.text
    assert 'no-store' in overview.headers['Cache-Control']
    assert client.get('/organizations/observe/3').status_code == 404
    assert client.get('/organizations/observe/4').status_code == 200
    for section, label, secret in (
        ('providers', 'ISP-B', 'PRIVATE PASSWORD'), ('wifi', 'Guest-B', 'PRIVATE WIFI'),
        ('software', 'Software-B', 'PRIVATE LICENSE'), ('tickets', 'Ticket-B', 'PRIVATE DISCUSSION'),
    ):
        page = client.get(f'/organizations/observe/2?section={section}')
        assert page.status_code == 200 and label in page.text and secret not in page.text
        assert 'PRIVATE LOGIN' not in page.text
    for section in ('password_manager', 'chat', 'kkm', 'notes', 'users', 'marketing'):
        assert client.get(f'/organizations/observe/2?section={section}').status_code == 404
    assert 'UNPUBLISHED NEWS' not in client.get('/organizations/observe/2?section=news').text
    assert 'UNPUBLISHED ARTICLE' not in client.get('/organizations/observe/2?section=articles').text
    assert 'News content 2' in client.get('/organizations/observe/2/news/2').text
    assert client.get('/organizations/observe/2/news/3').status_code == 404
    with client.session_transaction() as state:
        assert state['current_org_id'] == 1


def test_document_download_permissions_and_version_binding(observer_app):
    client = login(observer_app, 1)
    detail = client.get('/organizations/observe/2/documents/2')
    assert detail.status_code == 200 and 'B.pdf' in detail.text and 'C.pdf' not in detail.text
    download = client.get('/organizations/observe/2/documents/2/download/21')
    assert download.status_code == 200 and download.data == b'synthetic PDF B'
    assert 'attachment' in download.headers['Content-Disposition'] and 'no-store' in download.headers['Cache-Control']
    for path in ('/organizations/observe/2/documents/2/download/31',
                 '/organizations/observe/2/documents/3/download/31',
                 '/organizations/observe/3/documents/3/download/31',
                 '/organizations/observe/2/documents/2/download/22',
                 '/organizations/observe/2/documents/5'):
        assert client.get(path).status_code == 404, path
    no_docs = login(observer_app, 5)
    assert no_docs.get('/organizations/observe/2?section=documents').status_code == 404
    assert no_docs.get('/organizations/observe/2/documents/2/download/21').status_code == 404


def test_existing_mutation_scope_remains_unchanged(observer_app):
    client = login(observer_app, 4)
    assert 'Device-3' in client.get('/organizations/observe/3?section=devices').text
    # Observation does not allow even a local manager to switch to the unrelated org.
    change = client.post('/switch/3', data={'csrf_token': 'test-csrf', 'next': '/'})
    assert change.status_code == 403
    assert client.get('/devices/3/card').status_code == 404
    assert client.get('/edit_device/3').status_code == 404
    assert client.post('/delete_device/3').status_code in (403, 404)
    assert client.get('/documents/view/3').status_code == 404
    assert client.post('/documents/view/3/delete').status_code in (403, 404)
    assert client.post('/organizations/observe/3').status_code == 405
    assert client.post('/organizations/observe/3/documents/3/download/31').status_code == 405
    # Own organization is still writable according to prior permissions.
    assert client.post('/delete_device/1', data={'csrf_token': 'test-csrf'}).status_code == 302
    with observer_app.app_context():
        assert db.session.get(Device, 3) is not None
        assert db.session.get(Device, 1) is None
        assert db.session.get(Document, 3) is not None


def test_revocation_disabling_and_legacy_rights(observer_app):
    assert login(observer_app, 3).get('/organizations/observe').status_code == 403
    assert login(observer_app, 10, None).get('/organizations/observe/1').status_code == 404
    assert observer_app.test_client().get('/organizations/observe').status_code == 401
    client = login(observer_app, 2)
    assert client.get('/organizations/observe/3').status_code == 200
    with observer_app.app_context():
        db.session.add(ModuleSettings(module_key='devices', display_name='Devices', is_enabled=False))
        db.session.commit()
    assert client.get('/organizations/observe/3?section=devices').status_code == 404
    with observer_app.app_context():
        role = Role.query.filter_by(name='AllObserver').one()
        role.permissions.remove(Permission.query.filter_by(name='organizations_observe_all').one())
        db.session.commit()
        create_roles_tables(db.session)
        db.session.commit()
    assert client.get('/organizations/observe/3').status_code == 403


def test_observation_rights_are_delegable_only_with_existing_authority(observer_app):
    client = login(observer_app, 6, 'all')
    for right in ('organizations_observe_all', 'organizations_observe_children', 'helpdesk_observe'):
        assert client.post('/create_role', data={
            'name': 'Forbidden', 'csrf_token': 'test-csrf', right: 'on',
        }).status_code == 403
    local_actor = login(observer_app, 4)
    assert local_actor.post('/create_role', data={
        'name': 'Forbidden', 'csrf_token': 'test-csrf', 'organizations_observe_all': 'on',
    }).status_code == 403
    with observer_app.app_context():
        create_roles_tables(db.session)
        db.session.commit()
        for name in ('ScopeOnly', 'ChildObserver', 'AllObserver'):
            rights = {permission.name for permission in Role.query.filter_by(name=name).one().permissions}
            assert 'chat_access' not in rights
        built_in_rights = {permission.name for permission in Role.query.filter_by(name='SuperAdmin').one().permissions}
        assert {'organizations_observe_all', 'organizations_observe_children', 'helpdesk_observe'}.issubset(built_in_rights)
        reader_rights = {permission.name for permission in Role.query.filter_by(name='Reader').one().permissions}
        assert not reader_rights.intersection({'organizations_observe_all', 'organizations_observe_children', 'helpdesk_observe'})
