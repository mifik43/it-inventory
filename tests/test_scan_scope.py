from pathlib import Path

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
                                NetworkScan(id=i, name='scan', target_range='192.0.2.1', scan_type='ping', organization_id=i),
                                ScanTask(id=i, user_id=i, organization_id=i, scan_type='port', name='task', target='192.0.2.1')])
        db.session.add(WhitelistNetwork(organization_id=1, network='192.0.2.0/24'))
        db.session.commit()
    return app, app.test_client(), perms


def test_scope_and_targets(inventory):
    app, client, _ = inventory
    with app.app_context():
        assert allowed_target('192.0.2.0/25', 1) == '192.0.2.0/25'
        for value in ('192.0.2.0/23', '192.0.2.1;id', '::1', '192.0.3.1'):
            assert allowed_target(value, 1) is None
        assert not allowed_target('192.0.2.1', 2)
    for path in ('/network_graph/2/data', '/network_scan/2', '/security_scan/task/2', '/network_scan/device_info/2'):
        assert client.get(path).status_code == 404
    assert client.post('/security_scan/task/2/delete').status_code == 404
    assert client.post('/security_scan/start', data=dict(organization_id=2, scan_type='port')).status_code == 400
    assert client.post('/security_scan/start', data=dict(organization_id=1, scan_type='bruteforce')).status_code == 400


def test_explicit_network_registration_is_private_org_scoped_and_limited(inventory):
    app, _, _ = inventory
    with app.app_context():
        assert resolve_target('10.40.5.7/24', 1, 'u1') == (None, False)
        assert resolve_target('10.40.5.7/24', 1, 'u1', allow_register=True,
                              description='Филиал') == ('10.40.5.0/24', True)
        assert allowed_target('10.40.5.17', 1) == '10.40.5.17'
        assert allowed_target('10.40.5.17', 2) is None
        assert authorize_target('8.8.8.0/24', 1, 'u1') is None
        assert authorize_target('10.40.0.0/16', 1, 'u1') is None
        assert resolve_target('10.40.5.7/24', 1, 'u1') == ('10.40.5.0/24', False)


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
