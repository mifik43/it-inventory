import os
import re
from pathlib import Path

import pytest
from flask import Flask, g, session
from jinja2 import ChoiceLoader, DictLoader
from sqlalchemy.engine import make_url
from werkzeug.datastructures import MultiDict

from models import (
    SITE_LINKS,
    AuditEvent,
    Device,
    ModuleSettings,
    Organization,
    PrinterEvent,
    Site,
    StockMovement,
    User,
    db,
)
from templates.auth.session_security import enforce_browser_security
from templates.devices.devices import bluprint_devices_routes
from templates.roles.permissions import Permissions as P


@pytest.fixture(params=['sqlite', 'postgresql'])
def bulk_app(request):
    uri = 'sqlite://'
    if request.param == 'postgresql':
        uri = os.getenv('MIGRATION_TEST_DATABASE_URI')
        if not uri or os.getenv('ALLOW_DESTRUCTIVE_TEST_DB') != '1':
            pytest.skip('Изолированная PostgreSQL test_db не настроена')
        url = make_url(uri)
        assert url.get_backend_name() == 'postgresql' and url.host in {'localhost', '127.0.0.1', '::1'}
        assert url.database == os.getenv('TEST_DATABASE_NAME', 'test_db')
    app = Flask('device-bulk-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='device-bulk-test', SQLALCHEMY_DATABASE_URI=uri,
                      PUBLIC_ORIGIN='http://localhost')
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader])
    app.register_blueprint(bluprint_devices_routes)
    app.add_url_rule('/export/<data_type>', endpoint='export_data', view_func=lambda data_type: '')
    app.add_url_rule('/import/<data_type>', endpoint='import_data', view_func=lambda data_type: '')
    app.add_url_rule('/sites/<site_id>', endpoint='sites.detail', view_func=lambda site_id: '')
    db.init_app(app)
    permissions = [P.devices_read, P.devices_manage, P.sites_read, P.sites_manage]

    @app.before_request
    def test_identity():
        g._cached_user = db.session.get(User, session.get('user_id', 1))
        g._cached_permissions = permissions
        enforce_browser_security()

    with app.app_context():
        db.drop_all()
        db.create_all()
        db.session.add_all([Organization(id=1, name='Офис А'), Organization(id=2, name='Офис Б')])
        db.session.flush()
        db.session.add_all([User(id=1, username='manager', password_hash='unused', organization_id=1),
                            User(id=2, username='manager2', password_hash='unused', organization_id=1),
                            Site(id=10, name='Первый объект', organization_id=1),
                            Site(id=11, name='Второй объект', organization_id=1),
                            Site(id=20, name='Чужой объект', organization_id=2)])
        db.session.add_all([Device(id=i, name=f'Device-{i}', type='ПК', status='В использовании',
                                   location='Офис', organization_id=org)
                            for i, org in ((1, 1), (2, 1), (3, 2), (4, None))])
        db.session.flush()
        db.session.execute(SITE_LINKS['devices'].insert().values(site_id=10, resource_id=1))
        db.session.commit()
    yield app, permissions
    with app.app_context():
        db.session.remove()
        db.drop_all()
        db.engine.dispose()


def browser(app, actor=1, csrf='test-token'):
    client = app.test_client()
    client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
    with client.session_transaction() as state:
        state['user_id'] = actor
        state['browser_csrf_token'] = csrf
        state['current_org_id'] = 1
    return client


def preview(client, ids=(1, 2), operation='status', target='Резерв', csrf='test-token'):
    form = MultiDict([('device_id', str(value)) for value in ids] + [
        ('csrf_token', csrf), ('operation', operation), (operation, target)])
    return client.post('/devices/bulk/preview', data=form)


def token(response):
    match = re.search(r'name="preview" value="([^"]+)"', response.text)
    assert match, response.text
    return match.group(1)


def apply(client, signed, csrf='test-token', confirmed='yes'):
    return client.post('/devices/bulk/apply', data={'csrf_token': csrf, 'confirmed': confirmed, 'preview': signed})


def test_preview_and_atomic_apply(bulk_app):
    app, _ = bulk_app
    client = browser(app)
    html = client.get('/devices').text
    assert 'Массовое изменение' in html and 'Выбрать Device-1' in html
    assert 'Device-3' not in html and 'Чужой объект' not in html
    result = preview(client)
    assert result.status_code == 200 and result.cache_control.no_store
    assert 'В использовании' in result.text and 'Резерв' in result.text
    assert 'Device-3' not in result.text
    signed = token(result)
    with app.app_context():
        assert {device.status for device in Device.query.all()} == {'В использовании'}
        assert AuditEvent.query.count() == 0
    assert apply(client, signed, confirmed='no').status_code == 400
    assert apply(client, signed + 'x').status_code == 409
    assert apply(client, signed).status_code == 303
    assert apply(client, signed).status_code == 409
    with app.app_context():
        assert [db.session.get(Device, i).status for i in [1, 2, 3, 4]] == [
            'Резерв', 'Резерв', 'В использовании', 'В использовании']
        assert AuditEvent.query.filter_by(action='bulk_status', organization_id=1, actor_id=1).count() == 2


def test_stale_preview_and_other_session_actor_scope_rejected(bulk_app):
    app, permissions = bulk_app
    client = browser(app)
    signed = token(preview(client))
    assert apply(browser(app, actor=2), signed).status_code == 409
    assert apply(browser(app, csrf='other-token'), signed, csrf='other-token').status_code == 409
    permissions.append(P.organizations_manage_all)
    with client.session_transaction() as state:
        state['current_org_id'] = 'all'
    assert apply(client, signed).status_code == 409
    with client.session_transaction() as state:
        state['current_org_id'] = 1
    with app.app_context():
        db.session.get(Device, 2).status = 'В ремонте'
        db.session.commit()
    assert apply(client, signed).status_code == 409
    with app.app_context():
        assert db.session.get(Device, 1).status == 'В использовании'
        assert db.session.get(Device, 2).status == 'В ремонте'
        assert AuditEvent.query.count() == 0


def test_scope_permission_csrf_and_limits(bulk_app):
    app, permissions = bulk_app
    client = browser(app)
    assert preview(client, ids=(1, 3)).status_code == 404
    assert preview(client, ids=(1, 4)).status_code == 404
    assert preview(client, ids=(1, 1)).status_code == 400
    assert preview(client, ids=tuple(range(1, 52))).status_code == 400
    assert preview(client, target='Списано').status_code == 400
    assert preview(client, csrf='wrong').status_code == 403
    assert preview(client, target='a' * 17000).status_code == 413
    signed = token(preview(client))
    permissions.remove(P.devices_manage)
    assert 'Массовое изменение' not in client.get('/devices').text
    assert preview(client).status_code == 403
    assert apply(client, signed).status_code == 403
    permissions.append(P.devices_manage)
    with app.app_context():
        db.session.add(ModuleSettings(module_key='devices', display_name='Устройства', is_enabled=False))
        db.session.commit()
    assert preview(client).status_code == 403
    assert apply(client, signed).status_code == 403


def test_stock_and_printer_constraints(bulk_app):
    app, _ = bulk_app
    client = browser(app)
    signed = token(preview(client))
    with app.app_context():
        db.session.add(StockMovement(organization_id=1, device_id=2, action='receive', actor_name='Manager', after='{}'))
        db.session.add(PrinterEvent(device_id=1, action='service', actor_name='Manager'))
        db.session.commit()
    assert apply(client, signed).status_code == 409
    stock = preview(client)
    assert stock.status_code == 200 and 'учитывается на складе' in stock.text and 'name="preview"' not in stock.text
    printer = preview(client, operation='type', target='Монитор')
    assert 'история обслуживания принтера' in printer.text and 'name="preview"' not in printer.text
    with app.app_context():
        assert all(device.status == 'В использовании' and device.type == 'ПК' for device in Device.query.all())
        assert AuditEvent.query.count() == 0


def test_site_additive_only_and_scoped(bulk_app):
    app, permissions = bulk_app
    client = browser(app)
    assert preview(client, operation='site', target='20').status_code == 404
    result = preview(client, operation='site', target='11')
    assert result.status_code == 200 and 'Второй объект' in result.text
    signed = token(result)
    permissions.remove(P.sites_manage)
    assert preview(client, operation='site', target='11').status_code == 403
    assert apply(client, signed).status_code == 403
    permissions.append(P.sites_manage)
    assert apply(client, signed).status_code == 303
    with app.app_context():
        links = db.session.execute(db.select(SITE_LINKS['devices'])).all()
        assert set(links) == {(10, 1), (11, 1), (11, 2)}
        assert AuditEvent.query.filter_by(action='bulk_site').count() == 2
    assert apply(client, signed).status_code == 409
    result = preview(client, operation='site', target='11')
    assert 'Без изменений' in result.text and 'name="preview"' not in result.text
    permissions.append(P.organizations_manage_all)
    with client.session_transaction() as state:
        state['current_org_id'] = 'all'
    assert preview(client, ids=(1, 3), operation='site', target='11').status_code == 400


def test_renamed_site_invalidates_preview(bulk_app):
    app, _ = bulk_app
    client = browser(app)
    signed = token(preview(client, operation='site', target='11'))
    with app.app_context():
        db.session.get(Site, 11).name = 'Переименован'
        db.session.commit()
    assert apply(client, signed).status_code == 409
    with app.app_context():
        assert db.session.execute(db.select(SITE_LINKS['devices'])).all() == [(10, 1)]


def test_rollback_entire_batch_on_db_failure(bulk_app, monkeypatch):
    from sqlalchemy.exc import SQLAlchemyError

    from templates.devices import bulk

    app, _ = bulk_app
    client = browser(app)
    signed = token(preview(client))
    original_audit = bulk.admin_event
    calls = []

    def fail_second(*args):
        calls.append(args)
        if len(calls) == 2:
            raise SQLAlchemyError('Synthetic write failure')
        original_audit(*args)
        db.session.flush()  # First row committed to transaction but not database.

    monkeypatch.setattr(bulk, 'admin_event', fail_second)
    assert apply(client, signed).status_code == 409 and len(calls) == 2
    with app.app_context():
        assert all(device.status == 'В использовании' for device in Device.query.all())
        assert AuditEvent.query.count() == 0


def test_concurrent_apply_same_preview(bulk_app):
    from concurrent.futures import ThreadPoolExecutor

    app, _ = bulk_app
    with app.app_context():
        if db.engine.dialect.name != 'postgresql':
            pytest.skip('Проверка построчной блокировки PostgreSQL')
    signed = token(preview(browser(app)))

    def run():
        return apply(browser(app), signed).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(run) for _ in range(2)]
        assert sorted(future.result(timeout=10) for future in futures) == [303, 409]
    with app.app_context():
        assert AuditEvent.query.filter_by(action='bulk_status').count() == 2
        assert [db.session.get(Device, i).status for i in [1, 2]] == ['Резерв', 'Резерв']


def test_type_changes_only_selected_devices(bulk_app):
    app, _ = bulk_app
    client = browser(app)
    with app.app_context():
        db.session.get(Device, 2).type = 'Монитор'
        db.session.commit()
    result = preview(client, operation='type', target='Монитор')
    assert 'Без изменений' in result.text
    assert apply(client, token(result)).status_code == 303
    with app.app_context():
        assert [db.session.get(Device, i).type for i in [1, 2, 3, 4]] == ['Монитор', 'Монитор', 'ПК', 'ПК']
        assert AuditEvent.query.filter_by(action='bulk_type').count() == 1
