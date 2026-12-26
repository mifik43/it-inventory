"""Remote diagnostics use a fake socket; no actual devices or credentials contacted."""
import errno
from datetime import timedelta
from unittest.mock import MagicMock

import pytest

from models import Device, DeviceEquipment, PasswordFolder, RemoteAccessEvent, User, UserRole, VaultReadEvent, db
from templates.auth.session_security import credential_stamp
from templates.devices import diagnostics
from templates.devices.remote import profile_version
from templates.roles.database_roles import save_role
from templates.roles.permissions import Permissions, Role
from tests.test_password_equipment import _post_equipment_connect, vault  # noqa: F401


@pytest.fixture
def diagnostic_client(vault):
    app, client = vault
    app.config.update(
        REMOTE_DIAGNOSTIC_NETWORKS='192.0.2.0/24',
        GUACAMOLE_PUBLIC_URL='https://gateway.example/guacamole/',
        GUACAMOLE_JSON_SECRET_KEY='0123456789abcdef0123456789abcdef',
    )
    with app.app_context():
        db.session.add(DeviceEquipment(id=10, device_id=1, name='Synthetic shell',
                                      kind='SSH', address='192.0.2.10', entry_id=1))
        db.session.add(DeviceEquipment(id=20, device_id=2, name='Other tenant', kind='RDP',
                                      address='192.0.2.20', entry_id=2))
        db.session.commit()
    assert client.get('/devices/1/equipment').status_code == 200
    return app, client


def form(app, client, profile_id=10):
    with app.app_context(), client.session_transaction() as state:
        item = db.session.get(DeviceEquipment, profile_id)
        return {'csrf_token': state['equipment_connect_csrf'], 'profile_version': profile_version(item, item.device)}


def test_tcp_check_records_metadata_and_renders_status_without_credentials(diagnostic_client, monkeypatch):
    app, client = diagnostic_client
    fake_socket = MagicMock()
    connection = fake_socket.return_value.__enter__.return_value
    monkeypatch.setattr(diagnostics.socket, 'socket', fake_socket)
    monkeypatch.setattr('templates.devices.devices.decrypt_password',
                        lambda *_: pytest.fail('A diagnostic must never decrypt a credential'))
    path = '/devices/1/equipment/10/diagnose'
    body = form(app, client)
    result = client.post(path, data={**body, 'host': '127.0.0.1', 'port': '9999'})
    assert result.status_code == 303
    connection.settimeout.assert_called_once_with(2.0)
    connection.connect.assert_called_once_with(('192.0.2.10', 22))
    connection.send.assert_not_called()
    connection.sendall.assert_not_called()
    connection.recv.assert_not_called()
    html = client.get(result.location).text
    assert 'TCP-порт доступен' in html and 'Проверить TCP' in html
    assert 'TCP-порт доступен' in client.get('/devices/connections').text
    history = client.get('/devices/connections/history?kind=diagnostic').text
    assert 'Synthetic shell' in history and 'TCP-порт доступен' in history
    assert 'vault-secret' not in history and '?data=' not in history and '#/client/' not in history
    with app.app_context():
        row = RemoteAccessEvent.query.one()
        assert (row.actor_id, row.organization_id, row.profile_id, row.outcome, row.port) == (1, 1, 10, 'tcp_open', 22)
        assert VaultReadEvent.query.count() == 0
    assert client.post(path, data=body).status_code == 303
    assert connection.connect.call_count == 1
    with app.app_context():
        assert RemoteAccessEvent.query.count() == 1
        db.session.get(DeviceEquipment, 10).address = '192.0.2.11'
        db.session.commit()
    assert 'Профиль изменён' in client.get('/devices/connections').text
    assert client.post(path, data=body).status_code == 409


@pytest.mark.parametrize('host,config,expected', [
    ('192.0.2.10', '', 'network_unconfigured'),
    ('192.0.2.10', '192.0.2.2/24', 'network_invalid'),
    ('192.0.2.10', '0.0.0.0/0', 'network_invalid'),
    ('192.0.2.10', '10.0.0.0/8', 'network_denied'),
    ('localhost', '192.0.2.0/24', 'numeric_ip_required'),
    ('127.0.0.1', '127.0.0.0/8', 'address_blocked'),
    ('169.254.169.254', '169.254.0.0/16', 'address_blocked'),
    ('::ffff:192.0.2.10', '::ffff:192.0.2.0/120', 'address_blocked'),
    ('fd00:ec2::254', 'fd00::/8', 'address_blocked'),
])
def test_probe_denied_before_socket(host, config, expected, diagnostic_client, monkeypatch):
    app, _ = diagnostic_client
    monkeypatch.setattr(diagnostics.socket, 'socket', lambda *_: pytest.fail('Unsafe target'))
    with app.app_context():
        app.config['REMOTE_DIAGNOSTIC_NETWORKS'] = config
        assert diagnostics.probe_tcp(host, 22) == (expected, None)


@pytest.mark.parametrize('exception,expected', [
    (ConnectionRefusedError(errno.ECONNREFUSED, 'synthetic'), 'tcp_refused'),
    (TimeoutError(), 'tcp_timeout'),
    (OSError(errno.ENETUNREACH, 'synthetic'), 'tcp_unreachable'),
])
def test_probe_classifies_network_errors(diagnostic_client, monkeypatch, exception, expected):
    app, _ = diagnostic_client
    fake_socket = MagicMock()
    fake_socket.return_value.__enter__.return_value.connect.side_effect = exception
    monkeypatch.setattr(diagnostics.socket, 'socket', fake_socket)
    with app.app_context():
        outcome, duration = diagnostics.probe_tcp('192.0.2.10', 22)
        assert outcome == expected and duration >= 0


def test_diagnostics_permissions_and_version(diagnostic_client, monkeypatch):
    app, client = diagnostic_client
    monkeypatch.setattr('templates.devices.devices.probe_tcp', lambda *_: pytest.fail('Unauthorized probe'))
    path = '/devices/1/equipment/10/diagnose'
    data = form(app, client)
    assert client.get(path).status_code == 405
    assert client.post(path, data={**data, 'csrf_token': 'bad'}).status_code == 400
    assert client.post(path, data={**data, 'profile_version': '0' * 64}).status_code == 409
    assert client.post('/devices/2/equipment/20/diagnose', data=form(app, client, 20)).status_code == 404
    with app.app_context():
        db.session.get(PasswordFolder, 1).organization_id = None
        db.session.commit()
    assert client.post(path, data=data).status_code == 404
    with app.app_context():
        assert RemoteAccessEvent.query.count() == 0


def test_history_launch_and_scope_are_not_claimed_as_connected(diagnostic_client):
    app, client = diagnostic_client
    assert _post_equipment_connect(client, 1, 10).status_code == 303
    with app.app_context():
        row = RemoteAccessEvent.query.one()
        assert row.outcome == 'launch_issued' and row.kind == 'launch'
        assert (row.actor_id, row.hostname, row.port) == (1, '192.0.2.10', 22)
        assert VaultReadEvent.query.count() == 1
        # Another actor in same org, and a distinct tenant: history follows live permissions.
        fields = {column.name: getattr(row, column.name) for column in RemoteAccessEvent.__table__.columns if column.name != 'id'}
        db.session.add(RemoteAccessEvent(**{**fields, 'actor_id': 2, 'actor': 'other-actor', 'profile_name': 'Same org activity'}))
        db.session.add(RemoteAccessEvent(**{**fields, 'organization_id': 2, 'actor_id': 2, 'actor': 'foreign-actor',
                                           'profile_name': 'Cross tenant activity'}))
        db.session.commit()
    html = client.get('/devices/connections/history').text
    assert 'Ссылка Guacamole выдана' in html and 'Synthetic shell' in html
    assert 'Same org activity' not in html and 'Cross tenant activity' not in html
    assert 'vault-secret' not in html
    assert client.get('/devices/connections/history?organization=2').status_code == 403
    with app.app_context():
        role = Role(None, 'auditor', permissions={Permissions.audit_view})
        save_role(role, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=role.id))
        db.session.commit()
    html = client.get('/devices/connections/history').text
    assert 'Same org activity' in html and 'Cross tenant activity' not in html
    with app.app_context(), client.session_transaction() as state:
        state.clear()
        state['user_id'] = 2
        state['credential_stamp'] = credential_stamp(db.session.get(User, 2))
        from auth_fixture import fixture_login
        fixture_login(client, state)
    html = client.get('/devices/connections/history').text
    assert 'Cross tenant activity' in html and 'Same org activity' not in html


def test_repeated_checks_across_profiles_are_rate_limited(diagnostic_client, monkeypatch):
    app, client = diagnostic_client
    fake_probe = MagicMock(return_value=('tcp_open', 1))
    monkeypatch.setattr('templates.devices.devices.probe_tcp', fake_probe)
    with app.app_context():
        item = db.session.get(DeviceEquipment, 10)
        endpoint = {'id': item.id, 'name': item.name, 'protocol': 'SSH',
                    'hostname': item.address, 'port': 22, 'version': profile_version(item, item.device)}
        actor = db.session.get(User, 1)
        for i in range(diagnostics.ACTOR_LIMIT):
            row = diagnostics.record_event(actor, item.device, {**endpoint, 'id': 100 + i}, 'diagnostic', 'tcp_open')
            row.created_at = diagnostics.now_utc() - timedelta(seconds=1)
        db.session.commit()
    assert client.post('/devices/1/equipment/10/diagnose', data=form(app, client)).status_code == 303
    fake_probe.assert_not_called()


def test_postgres_diagnostic_route_and_historical_event(logged_in_admin, monkeypatch):
    from cryptography.fernet import Fernet
    from models import Organization, PasswordEntry
    from templates.password_manager.crypto import encrypt_password

    client = logged_in_admin
    app = client.application
    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    monkeypatch.setitem(app.config, 'REMOTE_DIAGNOSTIC_NETWORKS', '192.0.2.0/24')
    fake_probe = MagicMock(return_value=('tcp_open', 7))
    monkeypatch.setattr('templates.devices.devices.probe_tcp', fake_probe)
    with app.app_context():
        actor = User.query.filter_by(username='admin').one()
        org = Organization(name='Synthetic diagnostics org')
        db.session.add(org)
        db.session.flush()
        actor.organization_id = org.id
        device = Device(name='Synthetic diagnostics device', type='server', location='Fixture',
                        organization_id=org.id, ip_address='192.0.2.44')
        folder = PasswordFolder(name='Synthetic diagnostics folder', organization_id=org.id)
        db.session.add_all([device, folder])
        db.session.flush()
        entry = PasswordEntry(name='Synthetic credentials', username='test-user', folder_id=folder.id,
                              password_encrypted=encrypt_password('test-only'), created_by=actor.id)
        db.session.add(entry)
        db.session.flush()
        item = DeviceEquipment(device_id=device.id, kind='SSH', name='Test profile', entry_id=entry.id)
        db.session.add(item)
        db.session.commit()
        device_id, item_id, device_org_id = device.id, item.id, org.id
    assert client.get(f'/devices/{device_id}/equipment').status_code == 200
    result = client.post(f'/devices/{device_id}/equipment/{item_id}/diagnose',
                         data=form(app, client, item_id))
    assert result.status_code == 303
    fake_probe.assert_called_once_with('192.0.2.44', 22, device_org_id)
    with app.app_context():
        event = RemoteAccessEvent.query.filter_by(profile_id=item_id).one()
        assert event.outcome == 'tcp_open' and event.duration_ms == 7
        assert VaultReadEvent.query.count() == 0
        db.session.delete(db.session.get(DeviceEquipment, item_id))
        db.session.commit()
        assert RemoteAccessEvent.query.filter_by(profile_id=item_id).count() == 1


def test_launch_and_diagnostic_rights_are_independent(diagnostic_client, monkeypatch):
    from models import Permission, Role as ORMRole
    app, client = diagnostic_client
    with app.app_context():
        role = ORMRole.query.filter_by(name='technician').one()
        launch = Permission.query.filter_by(name='remote_connect').one()
        role.permissions.remove(launch)
        db.session.commit()
    body = form(app, client)
    monkeypatch.setattr('templates.devices.devices.decrypt_password',
                        lambda *_: pytest.fail('Denied launch may not decrypt'))
    assert client.post('/devices/1/equipment/10/connect', data=body).status_code == 403
    assert 'Нет разрешения на запуск удалённого сеанса' in client.get('/devices/connections').text
    fake_socket = MagicMock()
    monkeypatch.setattr(diagnostics.socket, 'socket', fake_socket)
    assert client.post('/devices/1/equipment/10/diagnose', data=body).status_code == 303
    with app.app_context():
        role = ORMRole.query.filter_by(name='technician').one()
        role.permissions.remove(Permission.query.filter_by(name='remote_diagnose').one())
        db.session.commit()
    assert client.post('/devices/1/equipment/10/diagnose', data=body).status_code == 403
    assert fake_socket.call_count == 1
