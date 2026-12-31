from pathlib import Path

import pytest
from flask import Flask, abort, request
from jinja2 import ChoiceLoader, DictLoader

from models import (Device, ModuleSettings, Organization, Permission, Role, SITE_LINKS, Site,
                    StockItem, StockMovement, User, UserRole, db)
from templates.auth.session_security import credential_stamp, enforce_browser_security
from templates.base.module_registry import is_blueprint_enabled
from templates.devices.devices import bluprint_devices_routes
from templates.expenses.routes import expenses_bp
from templates.helpdesk.routes import helpdesk_bp
from templates.roles.database_roles import create_roles_tables
from templates.search.routes import search_bp
from templates.sites.routes import sites_bp
from templates.warehouse.routes import warehouse_bp


@pytest.fixture
def app():
    app = Flask('stock-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader,
    ])
    for bp in (warehouse_bp, bluprint_devices_routes, sites_bp, helpdesk_bp, search_bp, expenses_bp):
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
        db.session.add(Role(name='Supplies', permissions=Permission.query.filter(
            Permission.name.in_(['warehouse_read', 'warehouse_manage'])).all()))
        db.session.add_all([
            Organization(id=1, name='Org1'), Organization(id=2, name='Org2'),
            Site(id=1, organization_id=1, name='Office A'), Site(id=2, organization_id=1, name='Office B'),
            Site(id=3, organization_id=2, name='Office C'), Site(id=4, organization_id=1, name='Old', archived=True),
            Device(id=1, name='Laptop', organization_id=1, type='PC', location='Shelf', status='На складе'),
            Device(id=2, name='ForeignPC', organization_id=2, type='PC', location='Desk', status='На складе'),
            Device(id=3, name='Printer', organization_id=1, type='Printer', location='Desk',
                   status='В использовании', assigned_to='Legacy'),
        ])
        for uid, oid, role in [(1, 1, 'SuperAdmin'), (2, 1, 'Reader'), (3, 2, 'Reader'),
                               (4, 1, 'Reader'), (5, 1, 'Supplies')]:
            db.session.add(User(id=uid, username=f'user{uid}', password_hash='unused', organization_id=oid,
                                full_name=f'Employee {uid}', is_active=uid != 4))
            db.session.add(UserRole(user_id=uid, role_id=Role.query.filter_by(name=role).one().id))
        db.session.flush()
        db.session.execute(SITE_LINKS['devices'].insert().values(site_id=1, resource_id=1))
        db.session.commit()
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


def add_item(client, **values):
    return client.post('/warehouse/items/new', data={
        'name': 'Toner', 'category': 'cartridge', 'unit': 'pcs', 'quantity': 5, 'minimum': 2,
        'organization_id': 1, **values,
    })


def move(client, path, version, action, **values):
    return client.post(path, data=dict(version=version, action=action, **values))


def test_device_lifecycle_and_passports(app):
    client = login(app)
    path = '/warehouse/devices/1'
    assert 'Laptop' in client.get('/warehouse/?status=untracked').text
    assert move(client, path, 0, 'receive').status_code == 302
    assert 'Laptop' not in client.get('/warehouse/?status=untracked').text
    assert 'Employee 2' in client.get(path + '?action=issue').text
    assert 'Employee 4' not in client.get(path + '?action=issue').text
    assert move(client, path, 1, 'issue', employee_id=2, location='Desk 7').status_code == 302
    assert move(client, path, 2, 'issue', employee_id=1).status_code == 409
    assert move(client, path, 2, 'transfer', site_id=2, location='Desk 8').status_code == 302
    assert 'Laptop' in client.get('/warehouse/?employee_id=2').text
    assert 'Laptop' not in client.get('/warehouse/?employee_id=1').text
    assert 'Laptop' in client.get('/sites/2').text and 'Laptop' not in client.get('/sites/1').text
    with app.app_context():
        device = db.session.get(Device, 1)
        assert device.status == 'В использовании' and device.location == 'Desk 8'
        assert device.assigned_to == 'Employee 2'
        assert StockMovement.query.filter_by(action='issue').one().employee_id == 2
    assert move(client, path, 3, 'return', location='Shelf').status_code == 302
    assert 'Laptop' not in client.get('/warehouse/?employee_id=2').text
    assert move(client, path, 4, 'repair').status_code == 400
    assert move(client, path, 4, 'repair', note='Display').status_code == 302
    assert move(client, path, 5, 'issue', employee_id=2).status_code == 409
    assert move(client, path, 5, 'restored', note='Fixed').status_code == 302
    assert move(client, path, 6, 'retire', note='End of life').status_code == 400
    assert move(client, path, 6, 'retire', note='End of life', confirm=1).status_code == 302
    assert move(client, path, 7, 'receive').status_code == 409
    body = client.get(path).text
    assert 'Office A → Office B' in body and 'Fixed' in body and 'End of life' in body
    assert 'Laptop' in client.get('/warehouse/history?q=Employee+2&action=issue').text
    with app.app_context():
        device = db.session.get(Device, 1)
        assert device.status == 'Списано' and not device.assigned_to
        assert StockMovement.query.count() == 7


def test_receive_new_and_preserve_existing_assignments(app):
    client = login(app)
    data = dict(name='Server', type='server', serial_number='NEW-01', organization_id=1, location='Rack 3')
    assert client.post('/warehouse/receive', data=data).status_code == 302
    assert client.post('/warehouse/receive', data=data).status_code == 200
    assert move(client, '/warehouse/devices/3', 0, 'receive').status_code == 409
    assert move(client, '/warehouse/devices/3', 0, 'register').status_code == 302
    with app.app_context():
        assert Device.query.filter_by(serial_number='NEW-01').one().status == 'На складе'
        assert db.session.get(Device, 3).assigned_to == 'Legacy'
        assert StockMovement.query.count() == 2


def test_no_bypass_or_implicit_multi_site_change(app):
    client = login(app)
    path = '/warehouse/devices/1'
    link = '/sites/2/links/devices'
    assert client.post(link, data=dict(action='link', resource_id=1)).status_code == 302
    assert move(client, path, 0, 'receive').status_code == 400
    assert client.post(link, data=dict(action='unlink', resource_id=1)).status_code == 302
    assert move(client, path, 0, 'receive').status_code == 302
    assert client.post(link, data=dict(action='link', resource_id=1)).status_code == 409
    assert client.post('/sites/1/links/devices', data=dict(action='unlink', resource_id=1)).status_code == 409
    assert 'Laptop' not in client.get(link).text
    for key in ('location', 'assigned_to', 'status'):
        assert client.post('/edit_device/1', data={key: 'wrong'}).status_code == 409
    assert client.post('/delete_device/1').status_code == 409
    assert client.post('/edit_device/1', data=dict(name='Workstation', type='PC')).status_code == 302
    with app.app_context():
        device = db.session.get(Device, 1)
        assert device.name == 'Workstation' and device.status == 'На складе' and device.location == 'Shelf'


def test_supply_balances_thresholds_and_stale_changes(app):
    client = login(app)
    path = add_item(client).location
    assert 'Toner' not in client.get('/warehouse/?tab=low').text
    assert move(client, path, 1, 'issue', employee_id=2, quantity=3).status_code == 302
    assert 'Toner' in client.get('/warehouse/?tab=low').text
    assert path in client.get('/search/?q=Toner').text
    assert move(client, path, 1, 'issue', employee_id=2, quantity=3).status_code == 409
    for bad in (0, -1, 3, '1.2', 1000000000):
        assert move(client, path, 2, 'consume', quantity=bad).status_code == 400
    assert move(client, path, 2, 'receive', quantity=4).status_code == 302
    assert 'Toner' not in client.get('/warehouse/?tab=low').text
    assert move(client, path, 3, 'minimum', minimum=7).status_code == 302
    assert 'Toner' in client.get('/warehouse/?tab=low').text
    assert move(client, path, 4, 'retire', quantity=1, confirm=1).status_code == 400
    assert move(client, path, 4, 'retire', quantity=1, note='Damaged', confirm=1).status_code == 302
    assert move(client, path, 5, 'consume', quantity=5, note='<b>Test</b>').status_code == 302
    assert '&lt;b&gt;Test&lt;/b&gt;' in client.get(path).text
    with app.app_context():
        assert StockItem.query.one().quantity == 0
        assert StockMovement.query.count() == 6


def test_permissions_organization_scope_and_modules(app):
    client = login(app)
    reader = login(app, 2)
    supplies = login(app, 5)
    device = '/warehouse/devices/1'
    assert app.test_client().get('/warehouse/').status_code == 403
    assert login(app, 2, 'all').get('/warehouse/').status_code == 403
    assert reader.get('/warehouse/receive').status_code == 403
    assert add_item(reader).status_code == 403
    assert add_item(client, organization_id=2).status_code == 403
    path = add_item(client).location
    assert reader.get(path).status_code == 200
    assert move(reader, path, 1, 'receive', quantity=1).status_code == 403
    assert move(supplies, path, 1, 'issue', employee_id=2, quantity=1).status_code == 403
    assert supplies.get(device).status_code == 403
    assert move(client, device, 0, 'receive').status_code == 302
    assert move(reader, device, 2, 'repair', note='Fault').status_code == 403
    assert 'Laptop' not in supplies.get('/warehouse/history').text
    assert 'Toner' in supplies.get('/warehouse/').text
    for uid in (3, 4):
        assert move(client, device, 2, 'issue', employee_id=uid).status_code == 404
        assert move(client, path, 1, 'issue', employee_id=uid, quantity=1).status_code == 404
    for sid in (3, 4):
        assert move(client, device, 2, 'transfer', site_id=sid).status_code == 404
    foreign = login(app, 1, 2)
    assert foreign.get('/warehouse/?employee_id=2').status_code == 404
    assert foreign.get(device).status_code == foreign.get(path).status_code == 404
    assert move(foreign, path, 1, 'receive', quantity=1).status_code == 404
    assert 'Toner' not in foreign.get('/warehouse/history').text
    assert path not in foreign.get('/search/?q=Toner').text
    assert 'Toner' in login(app, 1, 'all').get('/warehouse/?tab=items').text
    with app.app_context():
        db.session.add(ModuleSettings(module_key='warehouse', display_name='Склад', is_enabled=False))
        db.session.commit()
    assert client.get(path).status_code == client.get('/warehouse/').status_code == 404
    assert path not in client.get('/search/?q=Toner').text
    assert '/warehouse/' not in client.get('/sites/1').text


def test_printer_consumption_and_refill(app):
    from models import PrinterEvent
    client = login(app)
    path = '/warehouse/printers/3'
    assert 'Printer' in client.get('/warehouse/printers').text
    assert client.get('/warehouse/printers/1').status_code == 404
    assert login(app, 5).get(path).status_code == 403
    assert login(app, org=2).get(path).status_code == 404
    assert move(login(app, 2), path, 0, 'install', item_id=1).status_code == 403
    assert add_item(client, name='Cartridge').status_code == 302
    assert add_item(client, category='supply').status_code == 302
    assert add_item(login(app, org=2), name='Foreign', organization_id=2).status_code == 302
    assert 'Cartridge' in client.get(path).text
    assert 'Toner' in client.get(path + '?action=refill').text
    for invalid in [2, 3]:
        assert move(client, path, 0, 'install', item_id=invalid).status_code == 404
    assert move(client, path, 0, 'install', item_id=1, meter=100, cartridge='C-44').status_code == 302
    assert move(client, path, 0, 'install', item_id=1).status_code == 409
    assert move(client, path, 1, 'refill', cartridge='C-44', meter=99).status_code == 400
    assert move(client, path, 1, 'refill', cartridge='C-44').status_code == 302
    assert move(client, path, 2, 'refill', cartridge='C-44', item_id=2, quantity=3).status_code == 302
    assert move(client, path, 3, 'supply', item_id=2, quantity=3).status_code == 400
    assert move(client, path, 3, 'supply', item_id=2, quantity=1).status_code == 302
    assert 'C-44' in client.get(path).text
    assert 'принтер №3' in client.get('/warehouse/history').text
    assert 'принтер №3' not in login(app, 5).get('/warehouse/history').text
    assert client.post('/delete_device/3').status_code == 409
    with app.app_context():
        assert [db.session.get(StockItem, i).quantity for i in (1, 2, 3)] == [4, 1, 5]
        assert PrinterEvent.query.count() == 4
        assert StockMovement.query.filter_by(action='consume').count() == 3


def test_rejected_device_transfer_keeps_destination_for_retry(app):
    client = login(app)
    path = '/warehouse/devices/1'
    assert move(client, path, 0, 'receive').status_code == 302

    # A same-room transfer is rejected as a no-op, without recording movement.
    rejected = move(client, path, 1, 'transfer', site_id=1, location='Shelf',
                    note='Moving to the new room')
    assert rejected.status_code == 400
    assert '<option value="1" selected>Office A</option>' in rejected.text
    assert 'name="location" value="Shelf"' in rejected.text
    assert 'Moving to the new room' in rejected.text

    # The destination remains selected when a different room name is too long.
    rejected = move(client, path, 1, 'transfer', site_id=2, location='x' * 201,
                    note='Moving to another office')
    assert rejected.status_code == 400
    assert '<option value="2" selected>Office B</option>' in rejected.text
    assert 'Moving to another office' in rejected.text
    assert 'Office C' not in rejected.text
    assert 'value="4"' not in rejected.text.split('id="site_id"', 1)[1].split('</select>', 1)[0]
    with app.app_context():
        assert db.session.get(Device, 1).location == 'Shelf'
        assert StockMovement.query.count() == 1

    # A direct GET has no pending transfer selected. After a successful retry
    # the usual redirect and stored location are unchanged.
    fresh = client.get(path + '?action=transfer')
    assert '<option value="1" selected>' not in fresh.text
    assert '<option value="2" selected>' not in fresh.text
    assert move(client, path, 1, 'transfer', site_id=2, location='Room 7',
                note='Moving to another office').status_code == 302
    with app.app_context():
        assert db.session.get(Device, 1).location == 'Room 7'
        assert StockMovement.query.filter_by(action='transfer').count() == 1
        assert StockMovement.query.count() == 2
