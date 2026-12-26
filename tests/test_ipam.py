from datetime import timedelta
from ipaddress import ip_network

import pytest

from models import Device, DeviceProfile, IpReservation, IpSubnet, ModuleSettings, db
from templates.availability.service import utcnow
from templates.ipam.addresses import address_page, special
from templates.ipam.routes import ipam_bp
from tests.test_sites import app, login


@pytest.fixture
def admin(app):
    app.register_blueprint(ipam_bp)
    client = login(app)
    assert client.get('/ipam/').status_code == 200
    return client


def post(client, path='/ipam/', **fields):
    with client.session_transaction() as state:
        token = state['browser_csrf_token']
    return client.post(path, data=dict(csrf_token=token, **fields))


def add(client, **values):
    return post(client, **dict(dict(organization_id=1, name='OfficeLAN', vlan=42, cidr='192.0.2.0/29',
                                   gateway='192.0.2.1'), **values))


def test_subnet_validation_and_ownership(app, admin):
    assert app.test_client().get('/ipam/').status_code == 403
    assert admin.post('/ipam/').status_code == 400
    assert add(admin, organization_id=2).status_code == 403
    for invalid in [dict(vlan=4095), dict(vlan=0), dict(cidr='192.0.2.1/24'), dict(cidr='oops'),
                    dict(gateway='192.0.2.7'), dict(gateway='192.0.3.1')]:
        assert add(admin, **invalid).status_code == 400
    assert add(admin).status_code == 302
    assert add(admin, cidr='192.0.2.0/24').status_code == 400
    assert add(admin, cidr='192.0.2.4/30', gateway='').status_code == 400
    assert 'OfficeLAN' in admin.get('/ipam/?q=192.0.2.4').text
    assert 'OfficeLAN' not in admin.get('/ipam/?q=192.0.2.40').text
    other = login(app, org=2)
    assert other.get('/ipam/1').status_code == 404
    other.get('/ipam/')
    assert add(other, organization_id=2, name='Foreign').status_code == 302
    assert admin.get('/ipam/2').status_code == 404
    assert post(admin, '/ipam/2', action='reserve', address='192.0.2.4', purpose='Test').status_code == 404
    reader = login(app, 3)
    assert 'Зарезервировать' not in reader.get('/ipam/1').text
    assert post(reader, '/ipam/1', action='delete', confirm='192.0.2.0/29').status_code == 403
    with app.app_context():
        db.session.add(ModuleSettings(module_key='ipam', display_name='IPAM', is_enabled=False))
        db.session.commit()
    assert admin.get('/ipam/').status_code == 404


def test_reservations_and_conflicts(app, admin):
    path = add(admin).location
    with app.app_context():
        db.session.get(Device, 1).ip_address = '192.0.2.2'
        db.session.get(Device, 2).ip_address = '192.0.2.2'
        db.session.add(DeviceProfile(device_id=1, organization_id=1, received_at=utcnow()-timedelta(days=3),
                                     low_space=False, data={'network': [dict(ips=['192.0.2.2','192.0.2.3'])]}))
        db.session.commit()
    page = admin.get(path).text
    assert 'Заняты · 2' in page and 'Свободны · 3' in page and 'Конфликты · 0' in page
    assert 'Router2' not in page and 'Агент · старше' in page
    for last in [0, 1, 2, 3, 7, 9]:
        assert post(admin, path, action='reserve', address=f'192.0.2.{last}', purpose='X').status_code == 409
    params = dict(action='reserve', address='192.0.2.4', purpose='Printer')
    assert post(admin, path, **params).status_code == 302
    assert post(admin, path, **params).status_code == 409
    assert 'Printer' in admin.get(path + '?view=reserved').text
    assert post(admin, path, action='delete', confirm='192.0.2.0/29').status_code == 409
    with app.app_context():
        db.session.add_all([Device(name=f'D{n}', organization_id=1, type='PC', location='Desk',
                                   ip_address=f'192.0.2.{n}') for n in (2,4)])
        db.session.commit()
    page = admin.get(path + '?view=conflict').text
    assert 'Конфликты · 2' in page and 'Printer' in page and 'Router1' in page
    assert post(admin, path, action='release', reservation_id=1).status_code == 302
    assert post(admin, path, action='edit', name='LAN', vlan=4000, gateway='192.0.2.6').status_code == 302
    assert 'VLAN 4000' in admin.get(path).text
    assert post(admin, path, action='delete', confirm='192.0.2.0/29').status_code == 302
    with app.app_context():
        assert IpSubnet.query.count() == IpReservation.query.count() == 0
        assert Device.query.count() == 4


def test_ipv6_and_point_to_point(admin):
    path = add(admin, cidr='2001:db8::/64', gateway='2001:db8::1').location
    assert '2001:db8::2' in admin.get(path + '?view=free').text
    assert post(admin, path, action='reserve', address='2001:0db8::0002', purpose='Host').status_code == 302
    assert 'Host' in admin.get(path + '?ip=2001:db8::2').text
    assert '2001:db8::ffff:ffff:ffff:ffff' in admin.get(path + '?view=free&page=9999999999999999999').text
    for cidr in ('192.0.2.0/31', '192.0.2.1/32', '2001:db8::/127', '2001:db8::1/128'):
        assert not special(ip_network(cidr))
    net = ip_network('192.0.2.0/24')
    rows = {net[i]: dict(state='used') for i in (0,1,3,7,9,47,50,51,60,106,108,253,255)}
    pages = [address_page(net, rows, 'free', n) for n in range(1,6)]
    assert [row['ip'] for page in pages for row in page['items']] == [str(ip) for ip in net if ip not in rows]


def test_postgres_ipam_with_agent(logged_in_admin):
    from models import Organization
    client = logged_in_admin
    org = Organization(name='Test LAN')
    db.session.add(org)
    db.session.flush()
    device = Device(name='Terminal', type='PC', location='Desk', organization_id=org.id)
    db.session.add(device)
    db.session.flush()
    db.session.add(DeviceProfile(device_id=device.id, organization_id=org.id, received_at=utcnow(),
                                 low_space=False, data={'network': [dict(ips=['192.0.2.3'])]}))
    db.session.commit()
    with client.session_transaction() as state:
        state['current_org_id'] = org.id
    assert 'IPAM' in client.get('/ipam/').text
    path = add(client, organization_id=org.id).location
    assert 'Terminal' in client.get(path).text
    assert '?ip=192.0.2.3' in client.get('/ipam/?q=192.0.2.3').text
    assert post(client, path, action='reserve', address='192.0.2.3', purpose='Test').status_code == 409


def test_ipam_granular_permissions_require_device_scope(app, admin):
    from models import Permission, Role
    with app.app_context():
        role = Role.query.filter_by(name='SuperAdmin').one()
        role.permissions.remove(Permission.query.filter_by(name='ipam_manage').one())
        db.session.commit()
    assert admin.get('/ipam/').status_code == 200
    assert add(admin).status_code == 403
    with app.app_context():
        role = Role.query.filter_by(name='SuperAdmin').one()
        role.permissions.remove(Permission.query.filter_by(name='ipam_read').one())
        db.session.commit()
    assert admin.get('/ipam/').status_code == 403
