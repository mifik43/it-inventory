from pathlib import Path
from io import StringIO
from types import SimpleNamespace
import subprocess

import pytest
from flask import Flask, g
from jinja2 import ChoiceLoader, DictLoader

from models import (db, NetworkDevice, NetworkGraph, NetworkGraphDevice, NetworkScan,
                    Organization, PasswordEntry, PasswordFolder, PortResult, ScanTask, User, WhitelistNetwork)
from templates.network_scan.network_scanner import bluprint_network_scan_routes
from templates.network_scan.scope import allowed_target, authorize_target, resolve_target
from templates.password_manager.routes import password_bp
from templates.roles.permissions import Permissions as P
from templates.security_scan.security_scan import bluprint_security_scan, parse_nmap_output


@pytest.fixture
def inventory():
    app = Flask(__name__, root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader])
    db.init_app(app)
    for bp in (bluprint_network_scan_routes, bluprint_security_scan, password_bp):
        app.register_blueprint(bp)
    perms = [P.network_scan_manage, P.security_scan_manage, P.password_manager_read]

    @app.before_request
    def identity():
        g._cached_user = db.session.get(User, 1)
        g._cached_permissions = perms

    with app.app_context():
        db.create_all()
        for i in (1, 2):
            db.session.add_all([Organization(id=i, name=f'org{i}'), User(id=i, organization_id=i, username=f'u{i}', password_hash='unused'),
                                PasswordFolder(id=i, organization_id=i, name='folder'),
                                PasswordEntry(id=i, folder_id=i, created_by=1, name=f'credential{i}', password_encrypted='secret-marker'),
                                NetworkGraph(id=i, organization_id=i, name='graph'), NetworkDevice(id=i, scan_id=i, ip_address='192.0.2.1'),
                                NetworkGraphDevice(graph_id=i, device_id=i),
                                NetworkScan(id=i, name='scan', target_range='192.168.10.1', scan_type='ping', organization_id=i),
                                ScanTask(id=i, user_id=i, organization_id=i, scan_type='port', name='task', target='192.168.10.1')])
        db.session.add(WhitelistNetwork(organization_id=1, network='192.168.10.0/24'))
        db.session.commit()
    return app, app.test_client(), perms


def test_scope_and_targets(inventory):
    app, client, _ = inventory
    with app.app_context():
        assert allowed_target('192.168.10.0/25', 1) == '192.168.10.0/25'
        for value in ('192.168.10.0/23', '192.168.10.1;id', '::1', '192.168.11.1', '192.168.10.7/25'):
            assert allowed_target(value, 1) is None
        assert not allowed_target('192.168.10.1', 2)
    for path in ('/network_graph/2/data', '/network_scan/2', '/security_scan/task/2', '/network_scan/device_info/2'):
        assert client.get(path).status_code == 404
    assert client.post('/security_scan/task/2/delete').status_code == 404
    assert client.post('/security_scan/start', data=dict(organization_id=2, scan_type='port')).status_code == 400
    assert client.post('/security_scan/start', data=dict(organization_id=1, scan_type='bruteforce')).status_code == 400


def test_explicit_network_registration_is_private_org_scoped_and_limited(inventory):
    app, _, perms = inventory
    perms.append(P.security_scan_whitelist)
    with app.test_request_context():
        app.preprocess_request()
        assert resolve_target('10.40.5.0/24', 1, 'u1') == (None, False)
        assert resolve_target('10.40.5.0/24', 1, 'u1', allow_register=True,
                              description='Филиал') == ('10.40.5.0/24', True)
        assert allowed_target('10.40.5.17', 1) == '10.40.5.17'
        assert allowed_target('10.40.5.17', 2) is None
        assert authorize_target('8.8.8.0/24', 1, 'u1') is None
        assert authorize_target('10.40.0.0/16', 1, 'u1') is None
        assert resolve_target('10.40.5.0/24', 1, 'u1') == ('10.40.5.0/24', False)
        assert authorize_target('10.40.6.7/24', 1, 'u1') is None


def test_credential_links(inventory):
    _, client, perms = inventory
    graph = '/network_graph/1/device/1/credentials'
    task = '/security_scan/task/1/credential'
    assert client.post(graph, json={'password_entry_id': 2}).status_code == 404
    assert client.post(task, data={'password_entry_id': 2}).status_code == 404
    assert client.post(graph, json={'password_entry_id': 1}).status_code == 200
    assert client.post(task, data={'password_entry_id': 1}).status_code == 302
    for path in ('/network_graph/1', '/security_scan/task/1'):
        page = client.get(path)
        assert page.status_code == 200 and 'credential1' in page.text
        assert 'credential2' not in page.text and 'secret-marker' not in page.text
    assert client.get('/network_graph/1/data').json['nodes'][0]['password_entry_id'] == 1
    assert client.get('/network_graph/1/device/1/password').status_code == 404
    assert client.post(task, data={'password_entry_id': ''}).status_code == 302
    perms.remove(P.password_manager_read)
    assert client.get('/network_graph/1/data').json['nodes'][0]['password_entry_id'] is None
    assert client.post(graph, json={'password_entry_id': None}).status_code == 403


def test_report_preserves_host(inventory):
    app, _, _ = inventory
    with app.app_context():
        xml = '<nmaprun>' + ''.join(f'<host><address addrtype="ipv4" addr="192.0.2.{i}"/><ports><port protocol="tcp" portid="22"><state state="open"/></port><port protocol="tcp" portid="23"><state state="closed"/></port></ports></host>' for i in (1, 2)) + '</nmaprun>'
        parse_nmap_output(1, xml)
        assert {(p.ip, p.port) for p in PortResult.query.all()} == {('192.0.2.1', 22), ('192.0.2.2', 22)}


def _no_scan_workers(monkeypatch):
    from templates.network_scan import network_scanner
    from templates.security_scan import security_scan
    started = []

    class Thread:
        def __init__(self, *, target, args, daemon=False):
            self.target, self.args = target, args

        def start(self):
            started.append((self.target, self.args))

    monkeypatch.setattr(network_scanner, 'threading', SimpleNamespace(Thread=Thread))
    monkeypatch.setattr(security_scan, 'threading', SimpleNamespace(Thread=Thread))
    return started


def test_separate_whitelist_permission_on_both_start_endpoints(inventory, monkeypatch):
    app, client, perms = inventory
    started = _no_scan_workers(monkeypatch)
    with app.app_context():
        db.session.add(WhitelistNetwork(organization_id=1, network='10.8.9.0/24', is_active=False))
        db.session.commit()
    assert 'id="add_network"' not in client.get('/network_scan').text
    assert 'id="add_network"' not in client.get('/security_scan/legacy').text
    for route, data in (
        ('/network_scan/start', dict(scan_mode='devices', target_range='10.8.9.0/24')),
        ('/security_scan/start', dict(scan_type='port', target='10.8.10.0/24')),
    ):
        assert client.post(route, data={**data, 'organization_id': 1, 'add_network': 'yes'}).status_code == 403
    with app.app_context():
        assert WhitelistNetwork.query.filter_by(network='10.8.9.0/24').one().is_active is False
        assert WhitelistNetwork.query.filter_by(network='10.8.10.0/24').count() == 0
        assert NetworkScan.query.count() == ScanTask.query.count() == 2
    assert not started
    # Already allowed scopes remain usable for operators; checkbox is irrelevant.
    assert client.post('/network_scan/start', data=dict(organization_id=1,
                       target_range='192.168.10.11', scan_mode='devices', add_network='yes')).status_code == 302
    assert client.post('/security_scan/start', data=dict(organization_id=1,
                       target='192.168.10.12', scan_type='port')).status_code == 302
    assert len(started) == 2
    perms.append(P.security_scan_whitelist)
    assert 'id="add_network"' in client.get('/network_scan').text
    assert client.post('/network_scan/start', data=dict(organization_id=1,
                       target_range='10.8.9.0/24', scan_mode='devices', add_network='yes')).status_code == 302
    assert client.post('/security_scan/start', data=dict(organization_id=1,
                       target='10.8.10.0/24', scan_type='port', add_network='yes')).status_code == 302
    with app.app_context():
        assert WhitelistNetwork.query.filter_by(network='10.8.9.0/24').one().is_active
        assert WhitelistNetwork.query.filter_by(network='10.8.10.0/24').one().is_active
    assert len(started) == 4


@pytest.mark.parametrize('bad', [
    '127.0.0.0/24', '169.254.169.254', '0.0.0.0/24', '224.0.0.0/24',
    '240.0.0.0/24', '192.0.2.0/24', '100.100.100.200', '198.18.0.0/24',
    '10.8.9.7/24', '10.8.8.0/23', '::1',
])
def test_bad_target_never_allowed_even_saved(inventory, monkeypatch, bad):
    app, client, perms = inventory
    perms.append(P.security_scan_whitelist)
    started = _no_scan_workers(monkeypatch)
    with app.app_context():
        db.session.add(WhitelistNetwork(organization_id=1, network=bad, is_active=True))
        db.session.commit()
        assert allowed_target(bad, 1) is None
        before = WhitelistNetwork.query.count()
    assert client.post('/security_scan/whitelist', data=dict(organization_id=1, network=bad)).status_code == 302
    assert client.post('/network_scan/start', data=dict(organization_id=1, scan_mode='devices',
                       target_range=bad, add_network='yes')).status_code == 302
    assert client.post('/security_scan/start', data=dict(organization_id=1, scan_type='port',
                       target=bad, add_network='yes')).status_code == 302
    assert 'Недопустимый диапазон' in client.get('/security_scan/whitelist').text
    with app.app_context():
        assert WhitelistNetwork.query.count() == before
        assert NetworkScan.query.count() == ScanTask.query.count() == 2
    assert not started


class _FakeNmap:
    def __init__(self, *, timeout=False, callback=None):
        self.args = ['nmap']
        self.stdout, self.stderr = StringIO(), StringIO()
        self.returncode = None
        self.timeout = timeout
        self.callback = callback
        self.terminated = self.killed = self.reaped = False

    def communicate(self, timeout):
        if self.callback:
            self.callback()
        if self.timeout:
            raise subprocess.TimeoutExpired(self.args, timeout)
        self.returncode = -15 if self.terminated else 0
        self.reaped = True
        return '<nmaprun/>', ''

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True

    def kill(self):
        self.killed = True
        self.returncode = -9

    def wait(self, timeout=None):
        if self.timeout and not self.killed:
            raise subprocess.TimeoutExpired(self.args, timeout)
        self.reaped = True
        return self.returncode


def test_nmap_timeout_reaps_and_removes_process(monkeypatch):
    from templates.security_scan import security_scan as module
    proc = _FakeNmap(timeout=True)
    monkeypatch.setattr(module.subprocess, 'Popen', lambda *args, **kwargs: proc)
    with pytest.raises(subprocess.TimeoutExpired):
        module.run_nmap('192.168.10.1', 'quick', 42)
    assert proc.terminated and proc.killed and proc.reaped
    assert proc.stdout.closed and proc.stderr.closed
    assert 42 not in module.active_port_scans


def test_port_cancellation_uses_correct_task_and_terminal_status(inventory, monkeypatch):
    from templates.security_scan import security_scan as module
    app, client, _ = inventory
    with app.app_context():
        db.session.get(ScanTask, 1).profile = 'quick'
        db.session.get(ScanTask, 1).status = 'pending'
        db.session.get(NetworkScan, 1).status = 'pending'
        db.session.commit()
    # Both tables use independently generated IDs; target the explicit kind.
    assert client.post('/network_scan/stop', data={'scan_id': 1}).status_code == 400
    proc = _FakeNmap(callback=lambda: (
        client.post('/network_scan/stop', data={'scan_id': 1, 'scan_kind': 'port'})
    ))
    monkeypatch.setattr(module.subprocess, 'Popen', lambda *args, **kwargs: proc)
    module.run_scan_task(app, 1)
    assert proc.terminated and proc.reaped
    assert 1 not in module.active_port_scans
    with app.app_context():
        assert db.session.get(ScanTask, 1).status == 'cancelled'
        assert db.session.get(NetworkScan, 1).status == 'pending'
        assert PortResult.query.count() == 0
    assert client.post('/network_scan/stop', data={'scan_id': 1, 'scan_kind': 'port'}).status_code == 409


def test_cancelled_pending_port_task_never_spawns(inventory, monkeypatch):
    from templates.security_scan import security_scan as module
    app, client, _ = inventory
    with app.app_context():
        db.session.get(ScanTask, 1).status = 'pending'
        db.session.get(ScanTask, 1).profile = 'quick'
        db.session.commit()
    assert client.post('/network_scan/stop', data={'scan_id': 1, 'scan_kind': 'port'}).status_code == 302
    monkeypatch.setattr(module.subprocess, 'Popen', lambda *args, **kwargs: pytest.fail('must not launch'))
    module.run_scan_task(app, 1)
    with app.app_context():
        assert db.session.get(ScanTask, 1).status == 'cancelled'
