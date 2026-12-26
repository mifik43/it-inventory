from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
import socket

from openpyxl import load_workbook
import pytest

from models import Device, DeviceMonitor, DeviceOutage, DeviceProfile, ModuleSettings, Role, db
from scripts import device_signal
from templates.availability.profiles import validate_report
from templates.availability.routes import availability_bp
from templates.availability.service import utcnow
from templates.inventory.routes import inventory_bp
from tests.test_availability import PATH, ROOT, configure, key, signal
from tests.test_sites import app, login


@pytest.fixture
def enrolled(app):
    app.register_blueprint(availability_bp)
    app.register_blueprint(inventory_bp)
    client = login(app)
    assert client.get(PATH).status_code == 200
    return client, key(configure(client))


@pytest.fixture
def report():
    return dict(hostname='Computer01', os='Test OS', arch='x86_64', cpu='Processor 9000', cores=4, threads=8,
                ram=8 * 2**30, disks=[dict(name='/', fs='ext4', total=100 * 2**30, free=9 * 2**30)],
                network=[dict(name='Ethernet', mac='de-ad-be-ef-00-01', ips=['192.0.2.1', '2001:db8::1'])])


def test_agent_card_changes_and_manual_data(app, enrolled, report):
    client, token = enrolled
    with app.app_context():
        device = db.session.get(Device, 1)
        device.specifications = 'Ручное описание'
        device.ip_address = '192.0.2.20'
        db.session.commit()
    assert signal(app, token, inventory=report).status_code == 204
    assert signal(app, token).status_code == 204
    for path in (PATH, '/inventory/d/1'):
        html = client.get(path).text
        assert 'Computer01' in html and 'Processor 9000' in html and '8.00 ГиБ' in html
        assert 'Свободно меньше 10%' in html and 'DE:AD:BE:EF:00:01' in html and '2001:db8::1' in html
        assert token not in html
    assert 'Ручное описание' in html and '192.0.2.20' in html
    assert 'Computer01' in client.get(ROOT + '?view=up&report=low&q=processor').text
    assert 'Computer01' not in client.get(ROOT + '?report=missing').text
    assert 'Router1' in client.get(ROOT + '?q=Computer01').text
    report['disks'][0]['free'] = 10 * 2**30
    report['network'][0]['ips'] = ['192.0.2.8']
    assert signal(app, token, inventory=report).status_code == 204
    assert 'Computer01' not in client.get(ROOT + '?report=low').text
    with app.app_context():
        assert DeviceProfile.query.one().changes == []
    report['ram'] *= 2
    assert signal(app, token, inventory=report).status_code == 204
    assert '8.00 ГиБ → 16.00 ГиБ' in client.get(PATH).text
    with app.app_context():
        profile = DeviceProfile.query.one()
        assert len(profile.changes) == 1
        profile.received_at = utcnow() - timedelta(hours=49)
        db.session.commit()
    assert 'Computer01' in client.get(ROOT + '?report=stale').text
    assert 'Отчёт старше 48 часов' in client.get('/inventory/d/1').text


def test_invalid_reports_do_not_recover_device_or_modify_data(app, enrolled, report):
    client, token = enrolled
    assert signal(app, token, 'down').status_code == 204
    for invalid in [None, [], {}, dict(report, organization_id=2), dict(report, hostname='a\x00b'),
                    dict(report, ram=True), dict(report, disks=[dict(name='/', fs='x', total=5, free=6)]),
                    dict(report, network=[dict(name='eth', mac=None, ips=['bad'])]),
                    dict(report, disks=report['disks'] * 2), dict(report, threads=10**30)]:
        assert signal(app, token, inventory=invalid).status_code == 400
    assert signal(app, token, 'down', inventory=report).status_code == 400
    assert signal(app, token, inventory={'extra': 'a' * 65536}).status_code == 413
    with app.app_context():
        assert DeviceProfile.query.count() == 0
        assert DeviceMonitor.query.one().state == 'down' and DeviceOutage.query.one().ended_at is None
    assert signal(app, token, inventory=report).status_code == 204
    with app.app_context():
        assert DeviceOutage.query.one().ended_at
    assert client.get(ROOT + '?report=bad').status_code == 400


def test_report_permissions_export_and_org_transfer(app, enrolled, report):
    client, token = enrolled
    report['hostname'] = '=1+2'
    assert signal(app, token, inventory=report).status_code == 204
    assert 'attachment' in client.get(ROOT + 'device_signal.py').headers['Content-Disposition']
    assert login(app, 3).get(ROOT + 'device_signal.py').status_code == 403
    assert app.test_client().get(ROOT + 'report.xlsx').status_code == 403
    book = load_workbook(BytesIO(client.get(ROOT + 'report.xlsx?report=low').data))
    assert book['Устройства'].max_row == 2 and book['Устройства']['F2'].data_type == 's'
    assert book['Устройства']['F2'].value == '=1+2'
    assert book['Разделы']['F2'].value == 9 and book['Сетевые адаптеры']['C2'].value == 'DE:AD:BE:EF:00:01'
    assert load_workbook(BytesIO(client.get(ROOT + 'report.xlsx?view=down').data))['Устройства'].max_row == 1
    with app.app_context():
        role = Role.query.filter_by(name='Reader').one()
        role.permissions = [p for p in role.permissions if p.name != 'monitoring_read']
        db.session.commit()
    reader = login(app, 3)
    assert reader.get(ROOT + 'report.xlsx').status_code == 403
    assert '=1+2' not in reader.get('/inventory/d/1').text
    assert configure(client, 'stop').status_code == 302
    assert signal(app, token, inventory=report).status_code == 401
    with app.app_context():
        db.session.get(Device, 1).organization_id = 2
        db.session.commit()
    other = login(app, org=2)
    assert '=1+2' not in other.get(PATH).text
    assert 'Router1' not in other.get(ROOT + '?report=present').text
    assert load_workbook(BytesIO(other.get(ROOT + 'report.xlsx?report=present').data))['Устройства'].max_row == 1
    with app.app_context():
        db.session.add(ModuleSettings(module_key='monitoring', display_name='M', is_enabled=False))
        db.session.commit()
    assert client.get(ROOT + 'device_signal.py').status_code == 404


def test_local_collector_keeps_adapters_separate(monkeypatch):
    import psutil
    def address(family, value):
        return SimpleNamespace(family=family, address=value)
    monkeypatch.setattr(psutil, 'net_if_addrs', lambda: {
        'A': [address(psutil.AF_LINK, 'de-ad-be-ef-00-01'), address(socket.AF_INET, '192.0.2.1')],
        'B': [address(socket.AF_INET6, '2001:db8::2')],
        'C': [address(socket.AF_INET, '127.0.0.1')],
    })
    monkeypatch.setattr(psutil, 'disk_partitions', lambda: [
        SimpleNamespace(device='/dev/test', mountpoint='/', fstype='ext4'),
        SimpleNamespace(device='server', mountpoint='/remote', fstype='nfs')])
    monkeypatch.setattr(device_signal.platform, 'system', lambda: 'Linux')
    data = validate_report(device_signal.collect_inventory())
    assert len(data['network']) == 2 and len(data['disks']) == 1
    assert data['network'][1] == dict(name='B', ips=['2001:db8::2'], mac=None)

    def denied():
        raise PermissionError
    monkeypatch.setattr(psutil, 'net_if_addrs', denied)
    assert device_signal.collect_inventory()['network'] == []


def test_windows_fixed_disks_skip_network_and_unavailable_volumes(monkeypatch):
    monkeypatch.setattr(device_signal.platform, 'system', lambda: 'Windows')
    partitions = [SimpleNamespace(device=name, mountpoint=name, opts=opts, fstype='NTFS')
                  for name, opts in [('C:', 'rw,fixed'), ('D:', 'rw,fixed'), ('Z:', 'rw,remote')]]

    def usage(path):
        assert path != 'Z:'
        if path == 'D:':
            raise PermissionError
        return SimpleNamespace(total=100, free=30)

    psutil = SimpleNamespace(disk_partitions=lambda: partitions, disk_usage=usage)
    assert device_signal._disks(psutil) == [dict(name='C:', total=100, free=30, fs='NTFS')]


def test_configuration_history_is_bounded_and_escaped(app, enrolled, report):
    client, token = enrolled
    for i in range(12):
        report['hostname'] = f'<b>Computer{i}</b>'
        assert signal(app, token, inventory=report).status_code == 204
    with app.app_context():
        changes = DeviceProfile.query.one().changes
        assert len(changes) == 10 and changes[0]['fields'][0][-1] == '<b>Computer11</b>'
    html = client.get(PATH).text
    assert '&lt;b&gt;Computer11&lt;/b&gt;' in html and '<b>Computer' not in html
