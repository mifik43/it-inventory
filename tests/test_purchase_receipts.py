"""Procurement/warehouse integration scenarios against isolated organizations."""
from datetime import date
from uuid import uuid4

import pytest

from models import (Device, InternalExpense, ITPurchase, ModuleSettings, Permission, PurchaseReceipt,
                    Role, StockItem, StockMovement, User, UserRole, db)
from tests.test_warehouse import app, login  # noqa: F401


@pytest.fixture
def purchase_fixture(app):
    with app.app_context():
        for uid, rights in [(6, ['expenses_view', 'warehouse_read', 'warehouse_manage']),
                            (7, ['expenses_view']), (8, ['expenses_view', 'warehouse_read', 'devices_read'])]:
            role = Role(name=f'purchase-role-{uid}', permissions=Permission.query.filter(Permission.name.in_(rights)).all())
            db.session.add(role)
            db.session.flush()
            db.session.add(User(id=uid, username=f'user{uid}', password_hash='unused', organization_id=1))
            db.session.add(UserRole(user_id=uid, role_id=role.id))
        for pid, org, status, category in ((1, 1, 'ordered', 'hardware'), (2, 1, 'ordered', 'hardware'),
                                           (3, 2, 'ordered', 'hardware'), (4, 1, 'planned', 'hardware'),
                                           (5, 1, 'ordered', 'software')):
            db.session.add(ITPurchase(id=pid, organization_id=org, month=date(2026, 12, 1), status=status,
                                      category=category, title=f'Purchase {pid}', supplier='', planned_kopecks=100000,
                                      request_key=str(uuid4()), created_by=1))
        db.session.add(StockItem(id=1, organization_id=1, name='Toner', category='cartridge', unit='pcs', quantity=5, minimum=2))
        db.session.add(StockItem(id=2, organization_id=2, name='ForeignStock', category='supply', unit='pcs', quantity=12, minimum=2))
        db.session.commit()
    return app


def token(client):
    client.get('/expenses/?org=1&month=2026-12')
    with client.session_transaction() as state:
        return state.get('browser_csrf_token', '')


def device_form(csrf, **overrides):
    return {'csrf_token': csrf, 'key': str(uuid4()), 'name': 'New server', 'type': 'server',
            'model': 'Test', 'serial_number': 'SYNTH-01', 'location': 'Shelf', 'note': 'Накладная 1', **overrides}


def stock_form(csrf, **overrides):
    return {'csrf_token': csrf, 'key': str(uuid4()), 'item_id': '1', 'quantity': '3', 'note': 'Delivery', **overrides}


BASE = '/expenses/1/purchases/1'


def test_purchase_device_origin_and_lifecycle(purchase_fixture):
    app = purchase_fixture
    c = login(app)
    t = token(c)
    assert 'Новая техника' in c.get(BASE).text
    form = device_form(t)
    assert c.post(BASE + '/receipt/device', data=form).status_code == 303
    assert c.post(BASE + '/receipt/device', data=form).status_code == 303
    assert c.post(BASE + '/receipt/device', data=form | {'name': 'Mismatch'}).status_code == 409
    assert c.post(BASE + '/receipt/device', data=device_form(t)).status_code == 409  # duplicate serial
    with app.app_context():
        device = Device.query.filter_by(serial_number='SYNTH-01').one()
        origin = PurchaseReceipt.query.one()
        assert origin.movement.device_id == device.id and origin.quantity == 1 and device.status == 'На складе'
        assert StockMovement.query.count() == 1 and InternalExpense.query.count() == 0
        assert ITPurchase.query.filter_by(id=1).one().status == 'ordered'
        device_id, movement_id = device.id, origin.movement_id
    assert 'New server' in c.get(BASE).text
    assert 'Purchase 1' in c.get(f'/warehouse/devices/{device_id}').text
    assert 'Purchase 1' in c.get(f'/devices/{device_id}/card').text
    assert c.post(BASE + '/transition', data={'csrf_token': t, 'version': '1', 'status': 'cancelled', 'reason': 'x'}).status_code == 409
    assert c.post(f'/warehouse/devices/{device_id}', data={'version': movement_id, 'action': 'repair', 'note': 'Repair'}).status_code == 302
    assert 'В ремонте' in c.get(BASE).text
    assert c.post(BASE + '/transition', data={'csrf_token': t, 'version': '1', 'status': 'received', 'reason': 'Complete'}).status_code == 303
    assert c.post(BASE + '/transition', data={'csrf_token': t, 'version': '2', 'status': 'posted', 'reason': 'Invoice',
                                             'actual_month': '2026-12', 'actual_amount': '1111.25'}).status_code == 303
    with app.app_context():
        assert PurchaseReceipt.query.count() == 1 and InternalExpense.query.one().amount_kopecks == 111125
        assert StockMovement.query.count() == 2


def test_inventory_receipt_is_atomic_and_idempotent(purchase_fixture):
    app = purchase_fixture
    c = login(app, 6)  # warehouse operator has financial read only
    t = token(c)
    assert 'Пополнение остатка' in c.get(BASE).text and 'Новая техника' not in c.get(BASE).text
    form = stock_form(t)
    assert c.post(BASE + '/receipt/item', data=form).status_code == 303
    assert c.post(BASE + '/receipt/item', data=form).status_code == 303
    assert c.post(BASE + '/receipt/item', data=form | {'quantity': '4'}).status_code == 409
    assert c.post(BASE + '/receipt/item', data=stock_form(t, item_id='2')).status_code == 404
    assert c.post(BASE + '/receipt/item', data=stock_form(t, quantity='0')).status_code == 400
    assert c.post(BASE + '/receipt/item', data=stock_form(t, quantity='999999999')).status_code == 400
    new = {'csrf_token': t, 'key': str(uuid4()), 'name': 'Cable', 'category': 'supply',
           'unit': 'pcs', 'quantity': '7', 'minimum': '2', 'note': 'Invoice'}
    assert c.post(BASE + '/receipt/new_item', data=new).status_code == 303
    assert c.post(BASE + '/receipt/new_item', data=new).status_code == 303
    assert c.post(BASE + '/receipt/new_item', data=new | {'key': str(uuid4())}).status_code == 409
    assert c.post(BASE + '/receipt/new_item', data=new | {'key': str(uuid4()), 'name': 'Empty', 'quantity': '0'}).status_code == 400
    assert c.post(BASE + '/transition', data={'csrf_token': t, 'version': '1', 'status': 'received', 'reason': 'x'}).status_code == 403
    with app.app_context():
        assert db.session.get(StockItem, 1).quantity == 8 and db.session.get(StockItem, 2).quantity == 12
        assert StockItem.query.filter_by(name='Cable').one().quantity == 7
        assert PurchaseReceipt.query.count() == StockMovement.query.count() == 2
        assert InternalExpense.query.count() == 0
    assert 'Purchase 1' in c.get('/warehouse/items/1').text
    assert 'Purchase 1' in c.get('/warehouse/history?q=Toner').text
    assert 'Purchase 1' not in login(app, 5).get('/warehouse/items/1').text
    assert 'Purchase 1' not in login(app, 5).get('/warehouse/history?q=Toner').text


def test_link_prior_physical_receipt_without_double_count(purchase_fixture):
    app = purchase_fixture
    c = login(app)
    t = token(c)
    assert c.post('/warehouse/items/1', data={'version': '0', 'action': 'receive', 'quantity': '4'}).status_code == 302
    with app.app_context():
        movement = StockMovement.query.one()
        mid = movement.id
    form = {'csrf_token': t, 'key': str(uuid4()), 'movement_id': str(mid)}
    assert 'Toner' in c.get(BASE + '/receipt/link?q=Toner').text
    assert c.post(BASE + '/receipt/link', data=form).status_code == 303
    assert c.post(BASE + '/receipt/link', data=form).status_code == 303
    assert c.post('/expenses/1/purchases/2/receipt/link', data=form | {'key': str(uuid4())}).status_code == 404
    with app.app_context():
        assert db.session.get(StockItem, 1).quantity == 9
        assert StockMovement.query.count() == 1
        assert PurchaseReceipt.query.one().quantity is None  # no guessing from legacy text
    assert 'Связанных поступлений пока нет' not in c.get(BASE).text
    assert 'См. движение' in c.get(BASE).text


def test_receipt_permissions_csrf_and_selected_org(purchase_fixture):
    app = purchase_fixture
    c = login(app)
    t = token(c)
    for path in ('/expenses/1/purchases/4/receipt/device', '/expenses/1/purchases/5/receipt/item'):
        assert c.get(path).status_code == 409
    assert c.get('/expenses/2/purchases/3/receipt/device').status_code == 403  # active org is 1
    assert c.post(BASE + '/receipt/device', data=device_form('bad')).status_code == 403
    assert c.post(BASE + '/receipt/device', data=device_form(t, organization_id='2')).status_code == 400
    assert c.post(BASE + '/receipt/device', data=device_form(t), headers={'Origin': 'https://other.invalid'}).status_code == 403
    assert login(app, 5).get(BASE).status_code == 403
    assert login(app, 7).get(BASE + '/receipt/item').status_code == 403
    assert login(app, 8).get(BASE + '/receipt/item').status_code == 403
    assert login(app, 6).get(BASE + '/receipt/device').status_code == 403
    with app.app_context():
        assert not PurchaseReceipt.query.count()
        db.session.add(ModuleSettings(module_key='warehouse', display_name='Склад', is_enabled=False))
        db.session.commit()
    assert c.get(BASE + '/receipt/device').status_code == 403
    assert 'Приёмка на склад' not in c.get(BASE).text
