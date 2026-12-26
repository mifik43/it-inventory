"""The consolidated card must compose existing read rules, never widen them."""
# ruff: noqa: F811  (pytest fixture imports intentionally shadow argument names)
from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from models import (
    SITE_LINKS,
    DeviceEquipment,
    DeviceMonitor,
    DeviceOutage,
    DeviceProfile,
    ModuleSettings,
    Permission,
    Role,
    ServiceDeadline,
    StockMovement,
    Ticket,
    UserRole,
    db,
)
from templates.availability.routes import availability_bp
from templates.availability.service import utcnow
from templates.deadlines.routes import deadlines_bp
from templates.deadlines.service import today
from templates.devices import diagnostics
from templates.devices.remote import profile_version
from templates.inventory.routes import inventory_bp
from templates.warehouse.routes import warehouse_bp
from tests.test_sites import app, login  # noqa: F401


@pytest.fixture
def card(app):
    for bp in (availability_bp, deadlines_bp, inventory_bp, warehouse_bp):
        app.register_blueprint(bp)
    app.config.update(GUACAMOLE_PUBLIC_URL='https://gateway.example/guacamole/',
                      GUACAMOLE_JSON_SECRET_KEY='0123456789abcdef0123456789abcdef',
                      REMOTE_DIAGNOSTIC_NETWORKS='192.0.2.0/24')
    now = utcnow()
    with app.app_context():
        db.session.execute(SITE_LINKS['devices'].insert(), [{'site_id': 1, 'resource_id': 1},
                                                           {'site_id': 2, 'resource_id': 1}])
        db.session.add_all([
            DeviceEquipment(id=10, device_id=1, kind='SSH', name='Local console', address='192.0.2.10', entry_id=1),
            DeviceEquipment(id=11, device_id=1, kind='RDP', name='Hidden old profile', address='192.0.2.11', entry_id=2),
            DeviceMonitor(device_id=1, organization_id=1, token_hash='monitor-hash-secret', timeout_minutes=5,
                          state='down', last_signal=now),
            DeviceProfile(device_id=1, organization_id=1, received_at=now, low_space=False, changes=[], data={
                'hostname': 'Local computer', 'os': 'Linux', 'arch': 'x86_64', 'cpu': 'CPU', 'ram': 2**30,
                'cores': 1, 'threads': 1, 'disks': [], 'network': [],
            }),
            DeviceProfile(device_id=1, organization_id=2, received_at=now, low_space=False, changes=[], data={
                'hostname': 'Foreign old computer',
            }),
            Ticket(id=1, organization_id=1, device_id=1, requester_id=3, title='Local ticket', description='Private detail',
                   priority='high', status='new', created_at=now, updated_at=now, response_due_at=now),
            Ticket(id=2, organization_id=2, device_id=1, requester_id=2, title='Foreign old ticket', description='Secret',
                   priority='high', status='new', created_at=now, updated_at=now, response_due_at=now),
            Ticket(id=3, organization_id=1, device_id=1, requester_id=1, title='Other employee ticket', description='Secret',
                   priority='high', status='new', created_at=now, updated_at=now, response_due_at=now),
            DeviceOutage(id=1, device_id=1, organization_id=1, started_at=now, reason='reported', ticket_id=1),
            DeviceOutage(id=2, device_id=1, organization_id=2, started_at=now - timedelta(days=1), ended_at=now,
                         reason='reported', ticket_id=2),
            StockMovement(device_id=1, organization_id=1, action='repair', actor_name='Local technician',
                          after='Local repair', note='Replace connector'),
            StockMovement(device_id=1, organization_id=2, action='repair', actor_name='Other technician',
                          after='Foreign old repair'),
            ServiceDeadline(device_id=1, organization_id=1, kind='maintenance', title='Local maintenance', due_on=today()),
            ServiceDeadline(device_id=1, organization_id=2, kind='maintenance', title='Foreign old maintenance', due_on=today()),
        ])
        db.session.commit()
    return login(app)


def test_card_integrates_existing_modules_and_preserves_old_qr_route(app, card):
    assert '/devices/1/card' in card.get('/devices').text
    for path in ('/devices/1/card', '/inventory/d/1'):
        response = card.get(path)
        assert response.status_code == 200
        html = response.text
        for visible in ('Router1', 'IT-000001', 'Office1', 'Local computer', 'Local console', 'Vault1',
                        'Подключиться · SSH', 'Проверить TCP', 'Local ticket', 'Other employee ticket',
                        'Local repair', 'Replace connector', 'Local maintenance', '/inventory/d/1/qr.png',
                        'Источник сообщил об аварии', '/helpdesk/?view=all&amp;device_id=1'):
            assert visible in html
        for hidden in ('Office2', 'Foreign old', 'Vault2', 'vault-secret', 'monitor-hash-secret', 'Private detail'):
            assert hidden not in html
    assert card.get('/devices/2/card').status_code == 404
    assert app.test_client().get('/devices/1/card').status_code == 403


def test_card_filters_ticket_scope_and_optional_sections(app, card):
    assert card.get('/helpdesk/?device_id=2').status_code == 404
    assert card.get('/helpdesk/new?organization_id=1&device_id=2').status_code == 404
    assert 'value="1" selected' in card.get('/helpdesk/new?organization_id=1&device_id=1').text
    assert 'Local ticket' in card.get('/helpdesk/?device_id=1').text
    assert 'Foreign old ticket' not in card.get('/helpdesk/?device_id=1').text
    with app.app_context():
        reader = Role.query.filter_by(name='Reader').one()
        reader.permissions.append(Permission.query.filter_by(name='helpdesk_submit').one())
        db.session.commit()
    client = login(app, 3)
    html = client.get('/devices/1/card').text
    assert 'Local ticket' in html and 'Other employee ticket' not in html
    assert 'Hidden old profile' not in html and 'Vault2' not in html
    assert 'Проверить TCP' not in html and 'Редактировать' not in html
    assert 'Other employee ticket' not in client.get('/helpdesk/?device_id=1').text
    with app.app_context():
        role = Role(name='Device-only', permissions=[Permission.query.filter_by(name='devices_read').one()])
        db.session.add(role)
        db.session.flush()
        db.session.query(UserRole).filter_by(user_id=3).delete()
        db.session.add(UserRole(user_id=3, role_id=role.id))
        db.session.add(ModuleSettings(module_key='inventory', display_name='Inventory', is_enabled=False))
        db.session.commit()
    # Dedicated permission is required even if device inventory is readable.
    assert 'Local maintenance' not in login(app, 3).get('/devices/1/card').text
    assert login(app, 3).get('/deadlines/').status_code == 403
    with app.app_context():
        db.session.add(ModuleSettings(module_key='deadlines', display_name='Maintenance', is_enabled=False))
        db.session.commit()
    html = login(app, 3).get('/devices/1/card').text
    assert 'Router1' in html and 'IT-000001' in html
    for hidden in ('Office1', 'Local computer', 'Local console', 'Vault1', 'Local ticket', 'Local repair',
                   'Local maintenance', 'Наклейки', 'Проверить TCP'):
        assert hidden not in html
    assert login(app, 3).get('/inventory/d/1').status_code == 404
    assert login(app, 3, 'all').get('/devices/1/card').status_code == 403


def test_tcp_check_returns_to_card_without_secret_or_user_controlled_redirect(app, card, monkeypatch):
    fake = MagicMock()
    monkeypatch.setattr(diagnostics.socket, 'socket', fake)
    card.get('/devices/1/card')
    with app.app_context(), card.session_transaction() as state:
        item = db.session.get(DeviceEquipment, 10)
        data = {'profile_version': profile_version(item, item.device), 'csrf_token': state['equipment_connect_csrf'],
                'return_to_card': '1', 'return_url': 'https://other.invalid/'}
    response = card.post('/devices/1/equipment/10/diagnose', data=data)
    assert response.status_code == 303 and response.location == '/devices/1/card#profile-10'
    assert 'TCP-порт доступен' in card.get(response.location).text
    fake.return_value.__enter__.return_value.connect.assert_called_once_with(('192.0.2.10', 22))
