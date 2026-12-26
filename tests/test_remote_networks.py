"""Remote allowlists: synthetic device profiles, fake DNS and no real connections."""
from unittest.mock import Mock

import pytest

from models import DeviceEquipment, RemoteAccessEvent, RemoteAllowedNetwork, RemoteNetworkChange, AuditEvent, UserRole, VaultReadEvent, db
from templates.auth.session_security import enforce_browser_security
from templates.devices.remote import profile_version
from templates.devices.remote_networks import effective_networks, resolve_launch_target
from templates.roles.database_roles import save_role
from templates.roles.permissions import Permissions as P, Role
from tests.test_password_equipment import vault, _decode_guac_payload, _parse_direct_guac_url  # noqa: F401

KEY = '0123456789abcdef0123456789abcdef'


def admin(app, client):
    with app.app_context():
        role = Role(None, 'network-control', permissions={P.roles_manage, P.organizations_manage_all})
        save_role(role, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=role.id))
        db.session.commit()
    with client.session_transaction() as state:
        state['current_org_id'] = 'all'
        state['browser_csrf_token'] = 'remote-test-csrf'


def add(client, org, cidr, label='Test office', token='remote-test-csrf'):
    return client.post(f'/devices/connections/networks/{org}/add',
                       data={'cidr': cidr, 'label': label, 'csrf_token': token})


def edit(client, org, rule, version=1, cidr='192.0.2.0/24', enabled='1'):
    return client.post(f'/devices/connections/networks/{org}/{rule}/edit', data={
        'cidr': cidr, 'label': 'Changed', 'version': version, 'is_active': enabled,
        'csrf_token': 'remote-test-csrf'})


def test_global_admin_can_manage_explicit_rules_with_history(vault):
    app, client = vault
    app.before_request(enforce_browser_security)
    client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
    assert client.get('/devices/connections/networks').status_code == 403
    assert add(client, 1, '192.0.2.0/24').status_code == 403
    admin(app, client)
    # First add preserves inherited networks but no other organization's rules.
    assert client.get('/devices/connections/networks?organization_id=1').status_code == 200
    assert add(client, 1, '192.0.2.1/24').status_code == 400
    assert add(client, 1, '0.0.0.0/0').status_code == 400
    assert add(client, 1, '192.0.2.0/24', token='invalid').status_code == 403
    assert client.post('/devices/connections/networks/1/add', headers={'Origin': 'https://other.invalid'},
                       data={'cidr': '192.0.2.0/24', 'csrf_token': 'remote-test-csrf'}).status_code == 403
    assert add(client, 1, '198.51.100.0/24').status_code == 303
    with app.app_context():
        rows = RemoteAllowedNetwork.query.filter_by(organization_id=1).all()
        assert {rule.cidr for rule in rows} == {'192.0.2.0/24', '2001:db8::/32', '198.51.100.0/24'}
        assert not RemoteAllowedNetwork.query.filter_by(organization_id=2).first()
        rule = RemoteAllowedNetwork.query.filter_by(organization_id=1, cidr='198.51.100.0/24').one()
        rid = rule.id
        assert RemoteNetworkChange.query.count() == 3
        assert AuditEvent.query.filter_by(resource='remote_networks').count() == 3
    assert edit(client, 2, rid).status_code == 404
    assert edit(client, 1, rid, cidr='203.0.113.0/24').status_code == 303
    assert edit(client, 1, rid, cidr='203.0.113.0/24').status_code == 409
    assert edit(client, 1, rid, version=2, cidr='203.0.113.0/24', enabled='0').status_code == 303
    with app.app_context():
        changes = RemoteNetworkChange.query.filter_by(rule_id=rid).order_by(RemoteNetworkChange.id).all()
        assert [(c.previous_cidr, c.cidr, c.is_active) for c in changes] == [
            (None, '198.51.100.0/24', True), ('198.51.100.0/24', '203.0.113.0/24', True),
            ('203.0.113.0/24', '203.0.113.0/24', False)]
        assert '203.0.113.0/24' not in {str(n) for n in effective_networks(1)[0]}
        for rule in RemoteAllowedNetwork.query.filter_by(organization_id=1).all():
            rule.is_active = False
        db.session.commit()
        assert effective_networks(1) == ((), 'network_unconfigured')  # no fallback on disabling the last rule
        assert effective_networks(2)[1] is None
    with client.session_transaction() as state:
        state['current_org_id'] = 1
    assert add(client, 2, '198.51.100.0/24').status_code == 404


@pytest.mark.parametrize('address,expected', [
    ('127.0.0.1', 'address_blocked'), ('169.254.169.254', 'address_blocked'),
    ('::ffff:192.0.2.1', 'address_blocked'), ('192.0.2.11', 'network_denied'),
    ('100.100.100.200', 'address_blocked'), ('168.63.129.16', 'address_blocked'),
])
def test_launch_blocks_address_before_decryption(vault, monkeypatch, address, expected):
    app, client = vault
    app.config.update(GUACAMOLE_PUBLIC_URL='https://gateway.example/guacamole/', GUACAMOLE_JSON_SECRET_KEY=KEY)
    with app.app_context():
        db.session.add(RemoteAllowedNetwork(organization_id=1, cidr='198.51.100.0/24', label='Other office'))
        db.session.add(DeviceEquipment(id=50, device_id=1, kind='SSH', name='Remote', address=address, entry_id=1))
        db.session.commit()
    decrypt = Mock(side_effect=AssertionError('Blocked target may not decrypt password'))
    monkeypatch.setattr('templates.devices.devices.decrypt_password', decrypt)
    assert 'Подключиться · SSH' in client.get('/devices/connections').text
    with app.app_context(), client.session_transaction() as state:
        item = db.session.get(DeviceEquipment, 50)
        body = {'csrf_token': state['equipment_connect_csrf'], 'profile_version': profile_version(item, item.device)}
    result = client.post('/devices/1/equipment/50/connect', data=body)
    assert result.status_code == 403
    assert not result.location
    decrypt.assert_not_called()
    with app.app_context():
        assert RemoteAccessEvent.query.one().outcome == expected
        assert VaultReadEvent.query.count() == 0


def test_dns_is_checked_and_pinned(vault, monkeypatch):
    app, client = vault
    app.config.update(GUACAMOLE_PUBLIC_URL='https://gateway.example/guacamole/', GUACAMOLE_JSON_SECRET_KEY=KEY)
    with app.app_context():
        db.session.add(RemoteAllowedNetwork(organization_id=1, cidr='192.0.2.0/24', label='Office'))
        db.session.add(DeviceEquipment(id=50, device_id=1, kind='SSH', name='Remote', address='fixture.test', entry_id=1))
        db.session.commit()
    resolver = Mock(return_value={'192.0.2.8', '127.0.0.1'})
    monkeypatch.setattr('templates.devices.remote_networks._resolve_addresses', resolver)
    client.get('/devices/connections')
    resolver.assert_not_called()  # rendering cannot perform DNS
    with app.app_context(), client.session_transaction() as state:
        item = db.session.get(DeviceEquipment, 50)
        body = {'csrf_token': state['equipment_connect_csrf'], 'profile_version': profile_version(item, item.device)}
    result = client.post('/devices/1/equipment/50/connect', data=body)
    assert result.status_code == 403
    resolver.return_value = {'192.0.2.8', '192.0.2.9'}
    result = client.post('/devices/1/equipment/50/connect', data=body)
    assert result.status_code == 303
    name, encrypted = _parse_direct_guac_url(result.location)
    connection = _decode_guac_payload(encrypted, KEY)['connections'][name]
    assert connection['parameters']['hostname'] == '192.0.2.8'
    with app.app_context():
        assert resolve_launch_target('192.0.2.8', 2)[1] is None
        assert VaultReadEvent.query.count() == 1
        assert RemoteAccessEvent.query.filter_by(outcome='launch_issued').one().hostname == '192.0.2.8'


def test_site_rules_enable_launch_and_tcp_without_environment(vault, monkeypatch):
    from templates.devices import diagnostics
    app, client = vault
    app.config.update(GUACAMOLE_PUBLIC_URL='https://gateway.example/guacamole/', GUACAMOLE_JSON_SECRET_KEY=KEY,
                      REMOTE_ACCESS_NETWORKS='', REMOTE_DIAGNOSTIC_NETWORKS='')
    admin(app, client)
    with app.app_context():
        db.session.add(DeviceEquipment(id=50, device_id=1, kind='SSH', name='Remote', address='192.0.2.10', entry_id=1))
        db.session.commit()
    assert '/equipment/50/connect"' not in client.get('/devices/connections').text
    assert add(client, 1, '192.0.2.0/24').status_code == 303
    page = client.get('/devices/connections').text
    assert '/equipment/50/connect"' in page
    assert 'Разрешённые подсети' in page
    with app.app_context(), client.session_transaction() as state:
        item = db.session.get(DeviceEquipment, 50)
        rule = RemoteAllowedNetwork.query.filter_by(organization_id=1).one()
        rid = rule.id
        body = {'csrf_token': state['equipment_connect_csrf'], 'profile_version': profile_version(item, item.device)}
    assert client.post('/devices/1/equipment/50/connect', data=body).status_code == 303
    assert edit(client, 1, rid, enabled='0').status_code == 303
    assert client.post('/devices/1/equipment/50/connect', data=body).status_code == 503
    monkeypatch.setattr(diagnostics.socket, 'socket', Mock(side_effect=AssertionError('No socket after denial')))
    assert client.post('/devices/1/equipment/50/diagnose', data=body).status_code == 303
    with app.app_context():
        assert RemoteAccessEvent.query.filter_by(kind='diagnostic').one().outcome == 'network_unconfigured'


def test_network_control_requires_separate_permission(vault):
    from models import Permission, Role as ORMRole
    app, client = vault
    admin(app, client)
    assert client.get('/devices/connections/networks').status_code == 200
    with app.app_context():
        role = ORMRole.query.filter_by(name='technician').one()
        role.permissions.remove(Permission.query.filter_by(name='remote_networks_manage').one())
        db.session.commit()
    assert client.get('/devices/connections/networks').status_code == 403
    assert add(client, 1, '192.0.2.0/24').status_code == 403
    assert 'Разрешённые подсети</a>' not in client.get('/devices/connections').text
