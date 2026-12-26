from io import BytesIO
from datetime import datetime
from pathlib import Path

import pytest
from flask import Flask, abort, request
from jinja2 import ChoiceLoader, DictLoader
from openpyxl import load_workbook
from werkzeug.security import generate_password_hash

from models import (Device, InventoryCheck, InventoryLine, ModuleSettings, Organization, Permission,
                    Role, SITE_LINKS, Site, User, UserRole, db)
from templates.auth.session_security import credential_stamp, enforce_browser_security
from templates.auth.users import bluprint_user_routes
from templates.base.module_registry import is_blueprint_enabled
from templates.devices.devices import bluprint_devices_routes
from templates.inventory.routes import inventory_bp
from templates.roles.database_roles import create_roles_tables
from templates.sites.routes import sites_bp
from templates.warehouse.routes import warehouse_bp


@pytest.fixture
def app():
    app = Flask('inventory-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://',
                      PUBLIC_ORIGIN='https://inventory.example')
    app.jinja_loader = ChoiceLoader([DictLoader({
        'base/base.html': '''{% for msg in get_flashed_messages() %}{{ msg }}{% endfor %}
            {% block content %}{% endblock %}{% block scripts %}{% endblock %}''',
    }), app.jinja_loader])
    for bp in (inventory_bp, bluprint_devices_routes, sites_bp, warehouse_bp, bluprint_user_routes):
        app.register_blueprint(bp)
    app.before_request(enforce_browser_security)

    @app.before_request
    def modules():
        if not is_blueprint_enabled(request.blueprint):
            abort(404)

    db.init_app(app)
    with app.app_context():
        db.create_all()
        create_roles_tables(db.session)
        db.session.add(Role(name='Labels', permissions=[Permission.query.filter_by(name='devices_read').one()]))
        db.session.add_all([
            Organization(id=1, name='Org1'), Organization(id=2, name='Org2'),
            Site(id=1, organization_id=1, name='Office A'), Site(id=2, organization_id=1, name='Office B'),
            Site(id=3, organization_id=2, name='Foreign'), Site(id=4, organization_id=1, name='Old', archived=True),
        ])
        for uid, role in enumerate(['SuperAdmin', 'Reader', 'Labels'], 1):
            db.session.add(User(id=uid, username=f'user{uid}', password_hash=generate_password_hash('test', method='pbkdf2:sha256:1000'),
                                full_name=f'Employee {uid}', organization_id=1, is_active=True))
            db.session.add(UserRole(user_id=uid, role_id=Role.query.filter_by(name=role).one().id))
        for number in range(1, 8):
            db.session.add(Device(id=number, name=f'Device{number}', organization_id=2 if number == 7 else 1,
                                  serial_number=f'SN{number}', type='PC', location='Desk',
                                  status='Списано' if number == 6 else 'В использовании'))
        db.session.flush()
        db.session.execute(SITE_LINKS['devices'].insert(), [
            dict(site_id=sid, resource_id=n) for n, sid in [(1, 1), (2, 1), (3, 1), (4, 2), (6, 1), (7, 3)]
        ])
        db.session.commit()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


def login(app, uid=1):
    client = app.test_client()
    client.environ_base['HTTP_ORIGIN'] = app.config['PUBLIC_ORIGIN']
    with app.app_context():
        stamp = credential_stamp(db.session.get(User, uid))
    with client.session_transaction() as state:
        state.update(user_id=uid, credential_stamp=stamp, current_org_id=1)
        from auth_fixture import fixture_login
        fixture_login(client, state)
    return client


def start(client):
    response = client.post('/inventory/start', data={'site_id': 1})
    assert response.status_code == 302
    return response.location


def test_card_login_lookup_and_print(app):
    client = app.test_client()
    response = client.get('/inventory/d/1')
    assert response.location == '/users/login'
    client.environ_base['HTTP_ORIGIN'] = app.config['PUBLIC_ORIGIN']
    response = client.post('/users/login', data={'username': 'user2', 'password': 'test'})
    assert response.location == '/inventory/d/1'
    body = client.get(response.location).text
    assert 'IT-000001' in body and 'Office A' in body and '/warehouse/devices/1' in body
    assert 'Device7' not in client.get('/inventory/labels').text
    body = client.get('/inventory/labels?site_id=1').text
    assert 'Device1' in body and 'Device4' not in body and 'Device6' not in body
    assert 'Device2' not in client.get('/inventory/labels?q=SN1').text
    assert client.get('/inventory/labels?device_id=1').text.count('<img') == 1
    printed = client.post('/inventory/labels/print', data={'device_id': [1, 2, 1]})
    assert printed.text.count('<img') == 2 and 'https://inventory.example' in printed.text
    assert client.post('/inventory/labels/print', data={'device_id': [1] * 49}).status_code == 400
    for code in ('IT-000001', 'SN1', 'https://inventory.example/inventory/d/1'):
        assert client.post('/inventory/lookup', data={'code': code}).location == '/inventory/d/1'
    for data in ({'code': 'https://other.example/inventory/d/1'}, {'code': 'SN7'},
                 {'photo': (BytesIO(b'invalid'), 'bad.png')}):
        assert client.post('/inventory/lookup', data=data).location == '/inventory/'


def test_inventory_lifecycle_photo_discrepancies_and_report(app):
    client = login(app)
    assert 'Office A' in client.get('/inventory/?site_id=1').text
    path = start(client)
    assert start(client) == path
    assert path in client.get('/inventory/').text
    body = client.get(path).text
    assert 'Device1' in body and 'Device6' not in body and 'Device4' not in body
    image = client.get('/inventory/d/1/qr.png')
    assert image.mimetype == 'image/png'
    scan = path + '/scan'
    response = client.post(scan, data={'photo': (BytesIO(image.data), 'qr.png'), 'note': '=1+2'}, follow_redirects=True)
    assert 'IT-000001 · Device1 · Найдено' in response.text
    assert 'уже отмечено' in client.post(scan, data={'code': 'SN1'}, follow_redirects=True).text
    assert client.post(scan, data={'code': 'SN2', 'actual_site_id': 2}).status_code == 302
    assert client.post(scan, data={'code': 'SN4'}).status_code == 302
    assert client.post(scan, data={'code': 'SN5'}).status_code == 302
    body = client.get(path + '?state=moved').text
    assert 'Device2' in body and 'Device4' in body and 'Device1' not in body
    assert 'Device3' in client.get(path + '?state=missing').text
    assert 'Device5' in client.get(path + '?state=extra').text
    with app.app_context():
        assert InventoryCheck.query.count() == 1
        assert InventoryLine.query.count() == 5
        assert db.session.get(InventoryLine, (1, 1)).note == '=1+2'
        assert db.session.get(Device, 2).location == 'Desk'
        assert db.session.execute(SITE_LINKS['devices'].select().where(
            SITE_LINKS['devices'].c.resource_id == 2)).one().site_id == 1
    assert client.post(path + '/close').status_code == 400
    assert client.post(path + '/close', data={'confirm': 1}).status_code == 302
    assert 'Отметить устройство' not in client.get(path).text
    for action in ('/scan', '/undo/1', '/close'):
        assert client.post(path + action, data={'code': 'SN3', 'confirm': 1}).status_code == 409
    with app.app_context():
        db.session.get(Device, 1).name = 'Renamed'
        db.session.commit()
    book = load_workbook(BytesIO(client.get(path + '/report.xlsx').data))
    summary = dict(book['Сводка'].values)
    assert [summary[k] for k in ('В плане', 'Найдено', 'Перемещено', 'Не найдено', 'Вне списка')] == [3, 1, 2, 1, 1]
    sheet = book['Устройства']
    assert sheet['B2'].value == 'Device1' and sheet['K2'].value == 'Employee 1'
    assert sheet['L2'].value == '=1+2' and sheet['L2'].data_type == 's'
    assert start(client) != path


def test_undo_and_invalid_scans(app):
    client = login(app)
    path = start(client)
    for data in ({'code': 'SN5', 'actual_site_id': 2}, {'code': 'SN7'}, {'code': 'SN2', 'note': 'x' * 501}):
        client.post(path + '/scan', data=data)
    for sid in (3, 4):
        assert client.post(path + '/scan', data={'code': 'SN1', 'actual_site_id': sid}).status_code == 404
    with app.app_context():
        assert InventoryLine.query.filter(InventoryLine.scanned_at.is_not(None)).count() == 0
    for number in (1, 5):
        client.post(path + '/scan', data={'code': f'SN{number}'})
        undo = f'{path}/undo/{number}'
        assert client.post(undo, data={'stamp': 'old'}).status_code == 409
        with app.app_context():
            stamp = db.session.get(InventoryLine, (1, number)).scanned_at.isoformat()
        assert client.post(undo, data={'stamp': stamp}).status_code == 302
    with app.app_context():
        assert not db.session.get(InventoryLine, (1, 1)).scanned_at
        assert db.session.get(InventoryLine, (1, 5)) is None


def test_scan_rechecks_closed_state_after_decoding(app, monkeypatch):
    from templates.inventory import routes

    client = login(app)
    path = start(client)
    original = routes.scanned_device

    def close_during_scan(query):
        device = original(query)
        # Simulate another worker's update without refreshing the loaded ORM object.
        InventoryCheck.query.filter_by(id=1).update(
            {'closed_at': datetime.utcnow(), 'closed_by': 'Other'}, synchronize_session=False)
        return device

    monkeypatch.setattr(routes, 'scanned_device', close_during_scan)
    assert client.post(path + '/scan', data={'code': 'SN1'}).status_code == 409
    with app.app_context():
        assert db.session.get(InventoryLine, (1, 1)).scanned_at is None


def test_roles_organizations_and_modules(app):
    admin = login(app)
    path = start(admin)
    for sid in (3, 4):
        assert admin.post('/inventory/start', data={'site_id': sid}).status_code == 404
    reader = login(app, 2)
    assert reader.get('/inventory/d/7/qr.png').status_code == 404
    assert reader.post('/inventory/labels/print', data={'device_id': [1, 7]}).status_code == 404
    assert reader.get(path + '/report.xlsx').status_code == 200
    assert 'Отметить устройство' not in reader.get(path).text
    for route in ('/inventory/start', path + '/scan', path + '/undo/1', path + '/close'):
        assert reader.post(route).status_code == 403
    labels = login(app, 3)
    assert 'Office A' not in labels.get('/inventory/d/1').text
    assert 'История проверок' not in labels.get('/inventory/').text
    assert labels.get(path).status_code == labels.get('/inventory/labels?site_id=1').status_code == 403
    with admin.session_transaction() as state:
        state['current_org_id'] = 2
    assert admin.get(path).status_code == admin.get(path + '/report.xlsx').status_code == 404
    with app.app_context():
        db.session.add(ModuleSettings(module_key='sites', display_name='Sites', is_enabled=False))
        db.session.commit()
    assert reader.get(path).status_code == 403
    assert reader.get('/inventory/labels').status_code == 200
    with app.app_context():
        db.session.add(ModuleSettings(module_key='inventory', display_name='Inventory', is_enabled=False))
        db.session.commit()
    assert reader.get('/inventory/d/1').status_code == 404


def test_barcode_generation_print_and_database_match(app):
    client = login(app)
    assert 'Генератор QR и штрихкодов' in client.get('/inventory/').text
    page = client.get('/inventory/labels?q=IT-000001')
    assert 'Device1' in page.text and 'Device2' not in page.text and 'Code 128' in page.text
    card = client.get('/inventory/d/1')
    assert 'code128.png' in card.text and 'qr.png' in card.text
    assert client.get('/inventory/d/7/code128.png').status_code == 404
    assert client.get('/inventory/labels?device_id=1&format=bogus').status_code == 400
    sheet = client.post('/inventory/labels/print', data={'format': 'code128', 'device_id': [1, 2]})
    assert sheet.text.count('/code128.png') == 2 and 'qr.png' not in sheet.text
    png = client.get('/inventory/d/1/code128.png')
    assert png.mimetype == 'image/png'
    data = {'photo': (BytesIO(png.data), 'label.png')}
    assert client.post('/inventory/lookup', data=data).location == '/inventory/d/1'
    path = start(client)
    client.post(path + '/scan', data={'photo': (BytesIO(png.data), 'label.png')})
    assert 'Device1' in client.get(path + '?state=found').text
    client.post(path + '/scan', data={'code': 'IT-000002\r\n'})
    assert 'Device2' in client.get(path + '?state=found').text
    with app.app_context():
        assert InventoryLine.query.filter(InventoryLine.scanned_at.is_not(None)).count() == 2


def test_photo_with_multiple_codes_cannot_mark_wrong_device(app):
    from PIL import Image

    client = login(app)
    label = Image.new('L', (1000, 1000), 255)
    for n, kind, y in ((1, 'qr', 20), (2, 'code128', 550)):
        code = Image.open(BytesIO(client.get(f'/inventory/d/{n}/{kind}.png').data))
        label.paste(code, (50, y))
    output = BytesIO()
    label.save(output, 'JPEG')
    output.seek(0)
    response = client.post(start(client) + '/scan', data={'photo': (output, 'test.jpg')}, follow_redirects=True)
    assert 'одной наклейки' in response.text
    with app.app_context():
        assert InventoryLine.query.filter(InventoryLine.scanned_at.is_not(None)).count() == 0
