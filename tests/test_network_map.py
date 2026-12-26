"""Saved topology, explicit inventory links and read-only authorization; no live scans."""
# ruff: noqa: F811
from datetime import datetime
from pathlib import Path

import pytest
from flask import Flask, g
from jinja2 import ChoiceLoader, DictLoader
from sqlalchemy import text

from migrate_database import apply_sql_migrations
from models import (
    Device,
    DeviceMonitor,
    ModuleSettings,
    NetworkDevice,
    NetworkGraph,
    NetworkGraphDevice,
    NetworkScan,
    Organization,
    User,
    db,
)
from templates.devices.devices import bluprint_devices_routes
from templates.network_scan.network_scanner import bluprint_network_scan_routes
from templates.roles.permissions import Permissions as P
from tests.test_migrations import migration_database  # noqa: F401


def build_map_app(database_uri='sqlite://'):
    app = Flask('map-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI=database_uri)
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '''<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1">{% block styles %}{% endblock %}</head><body>{% block content %}{% endblock %}{% block scripts %}{% endblock %}</body></html>'''}), app.jinja_loader])
    db.init_app(app)
    app.register_blueprint(bluprint_network_scan_routes)
    app.register_blueprint(bluprint_devices_routes)
    permissions = [P.network_scan_manage, P.network_graph_read, P.devices_read, P.monitoring_read]

    @app.before_request
    def identity():
        g._cached_user = db.session.get(User, 1)
        g._cached_permissions = permissions

    with app.app_context():
        db.create_all()
        db.session.add_all([Organization(id=1, name='Office A'), Organization(id=2, name='Foreign office'),
                            User(id=1, organization_id=1, username='operator', password_hash='unused'),
                            NetworkGraph(id=1, organization_id=1, name='Topology A'),
                            NetworkGraph(id=2, organization_id=2, name='Foreign graph'),
                            NetworkScan(id=1, organization_id=1, name='Scan A', target_range='192.0.2.0/24', scan_type='ping'),
                            NetworkScan(id=2, organization_id=2, name='Foreign scan', target_range='192.0.2.0/24', scan_type='ping'),
                            NetworkScan(id=3, organization_id=1, name='More hosts', target_range='192.0.2.0/24', scan_type='ping')])
        for number, name, scan in [(1, 'Router', 1), (2, 'Printer', 1), (3, 'Unlinked station', 1),
                                   (4, 'Old link', 1), (5, 'New router', 3), (6, 'New host', 3), (9, 'Foreign host', 2)]:
            db.session.add(NetworkDevice(id=number, scan_id=scan, hostname=name, ip_address=f'192.0.2.{number}',
                                         mac_address=f'00:00:00:00:00:{number:02x}', last_seen=datetime(2026, 12, 24)))
        db.session.add_all([
            Device(id=101, organization_id=1, name='Local router', type='router', location='Desk', ip_address='192.0.2.1'),
            Device(id=102, organization_id=1, name='Local printer', type='printer', location='Desk', ip_address='192.0.2.2'),
            Device(id=103, organization_id=1, name='Matching IP but not linked', type='pc', location='Desk', ip_address='192.0.2.3'),
            Device(id=201, organization_id=2, name='Foreign inventory', type='router', location='Desk', ip_address='192.0.2.1'),
            DeviceMonitor(device_id=101, organization_id=1, token_hash='secret-token-a', timeout_minutes=5, state='down'),
            DeviceMonitor(device_id=102, organization_id=2, token_hash='secret-token-b', timeout_minutes=5, state='up'),
            DeviceMonitor(device_id=103, organization_id=1, token_hash='secret-token-c', timeout_minutes=5, state='up'),
            NetworkGraphDevice(id=1, graph_id=1, device_id=1, inventory_device_id=101, device_role='router'),
            NetworkGraphDevice(id=2, graph_id=1, device_id=2, parent_device_id=1, parent_confirmed=True,
                               inventory_device_id=102, comment='old comment'),
            NetworkGraphDevice(id=3, graph_id=1, device_id=3, parent_device_id=1, parent_confirmed=False),
            NetworkGraphDevice(id=9, graph_id=2, device_id=9),
            NetworkGraphDevice(id=4, graph_id=1, device_id=4, parent_device_id=9, parent_confirmed=True, inventory_device_id=201),
        ])
        db.session.commit()
    return app, permissions


@pytest.fixture
def topology():
    app, permissions = build_map_app()
    yield app, app.test_client(), permissions
    with app.app_context():
        db.session.remove()
        db.drop_all()


def test_saved_edges_status_and_scope(topology):
    _, client, permissions = topology
    data = client.get('/network_graph/1/data').json
    nodes = {node['id']: node for node in data['nodes']}
    assert set(nodes) == {1, 2, 3, 4}
    assert nodes[1]['status'] == 'down' and nodes[1]['inventory']['url'] == '/devices/101/card'
    assert nodes[2]['status'] == 'unmonitored'  # stale monitor belongs to another organization
    assert nodes[3]['status'] == 'unlinked' and nodes[3]['inventory'] is None
    assert nodes[4]['status'] == 'unlinked' and nodes[4]['parent_device_id'] is None
    assert {(e['from'], e['to'], e['confirmed']) for e in data['edges']} == {(1, 2, True), (1, 3, False)}
    body = client.get('/network_graph/1').text
    assert 'Local router' in body and '/devices/101/card' in body and 'старые неподтверждённые связи' in body
    assert 'Foreign inventory' not in body and 'secret-token' not in body and 'Foreign host' not in body
    assert 'Matching IP but not linked' not in body
    assert '/devices/101/card' in body and client.get('/devices/101/card').status_code == 200
    assert client.get('/network_graph/2/data').status_code == 404
    permissions.append(P.organizations_manage_all)
    with client.session_transaction() as state:
        state['current_org_id'] = 1
    assert client.get('/network_graph/2').status_code == 404
    assert client.post('/network_graph/create', data={'name': 'Out of scope', 'organization_id': 2}).status_code == 400
    with client.session_transaction() as state:
        state['current_org_id'] = 'all'
    assert client.get('/network_graph/2').status_code == 200


def test_viewer_and_disabled_module_do_not_expose_or_change_data(topology):
    app, client, permissions = topology
    permissions[:] = [P.network_graph_read, P.devices_read, P.monitoring_read]
    assert client.get('/network_graph/1').status_code == 200
    html = client.get('/network_graph/1').text
    assert 'map-edit-form' not in html and 'Добавить результаты сканирования' not in html
    assert 'Удалить' not in client.get('/network_graph').text
    assert client.get('/network_scan/1').status_code == 403
    for path in ('device/1/edit', 'device/1/hierarchy', 'device/1/comment', 'device/1/credentials',
                 'add_scan', 'remove_device/1', 'delete'):
        assert client.post('/network_graph/1/' + path, json={}).status_code == 403
    assert client.get('/network_graph/1/inventory_options').status_code == 403
    with app.app_context():
        db.session.add(ModuleSettings(module_key='monitoring', display_name='Monitoring', is_enabled=False))
        db.session.commit()
    assert client.get('/network_graph/1/data').json['nodes'][0]['status'] == 'restricted'
    permissions.remove(P.devices_read)
    data = client.get('/network_graph/1/data').json
    assert all(n['inventory'] is None and n['status'] == 'restricted' for n in data['nodes'])
    assert 'Local router' not in client.get('/network_graph/1').text


def test_import_never_guesses_or_changes_connections_and_remove_detaches(topology):
    app, client, _ = topology
    twice = '/network_graph/1/add_scan'
    assert client.post(twice, data={'scan_id': 2}).status_code == 404
    for scan in (1, 3, 3):
        assert client.post(twice, data={'scan_id': scan}).status_code == 302
    with app.app_context():
        rows = {r.device_id: r for r in NetworkGraphDevice.query.filter_by(graph_id=1)}
        assert len(rows) == 6 and rows[2].parent_device_id == 1 and rows[2].parent_confirmed
        assert rows[3].parent_device_id == 1 and not rows[3].parent_confirmed
        for number in (5, 6):
            assert rows[number].parent_device_id is None and not rows[number].parent_confirmed
            assert rows[number].inventory_device_id is None
    assert client.post('/network_graph/1/remove_device/1').status_code == 302
    with app.app_context():
        for number in (2, 3):
            row = NetworkGraphDevice.query.filter_by(graph_id=1, device_id=number).one()
            assert row.parent_device_id is None and not row.parent_confirmed
        assert db.session.get(Device, 101) is not None
    assert not client.get('/network_graph/1/data').json['edges']


def test_atomic_editor_validation_and_explicit_inventory_binding(topology):
    app, client, _ = topology
    path = '/network_graph/1/device/3/edit'
    choices = client.get('/network_graph/1/inventory_options?q=192.0.2.1').json
    assert {row['id'] for row in choices['items']} == {101}
    assert client.post(path, json={'comment': 'Do not save', 'inventory_device_id': 201}).status_code == 404
    with app.app_context():
        assert not db.session.get(NetworkGraphDevice, 3).comment
    assert client.post(path, json={'inventory_device_id': 103, 'parent_device_id': 1, 'parent_confirmed': True}).status_code == 200
    assert client.get('/network_graph/1/data').json['nodes'][2]['status'] == 'up'
    assert client.post('/network_graph/1/device/1/edit', json={'parent_device_id': 2, 'parent_confirmed': True}).status_code == 400
    assert client.post('/network_graph/1/device/2/edit', json={'parent_device_id': 3}).status_code == 400
    assert client.post('/network_graph/1/device/2/edit', json={'parent_device_id': 9, 'parent_confirmed': True}).status_code == 400
    assert client.post('/network_graph/1/device/2/edit', json={'parent_device_id': 3, 'parent_confirmed': True, 'comment': 'Reviewed link'}).status_code == 200
    with app.app_context():
        entry = db.session.get(NetworkGraphDevice, 2)
        assert entry.parent_device_id == 3 and entry.parent_confirmed and entry.comment == 'Reviewed link'
    assert client.get('/network_graph/2/inventory_options').status_code == 404


def test_network_map_migration_keeps_legacy_relationships_unconfirmed(migration_database):
    import templates.chat.chat_models  # noqa: F401 - register every production model on bootstrap.

    app = migration_database
    apply_sql_migrations(app)
    db.session.execute(text('ALTER TABLE network_graph_devices DROP COLUMN parent_confirmed, DROP COLUMN inventory_device_id'))
    db.session.execute(text("INSERT INTO organizations(id,name) VALUES (17,'Test office')"))
    db.session.execute(text("INSERT INTO network_graphs(id,name,organization_id) VALUES (17,'Legacy',17)"))
    db.session.execute(text("INSERT INTO network_scans(id,name,scan_type,target_range,organization_id) VALUES (17,'Legacy scan','ping','192.0.2.0/24',17)"))
    db.session.execute(text("INSERT INTO network_devices(id,scan_id,ip_address) VALUES (17,17,'192.0.2.1'),(18,17,'192.0.2.2')"))
    db.session.execute(text('INSERT INTO network_graph_devices(id,graph_id,device_id) VALUES (17,17,17)'))
    db.session.execute(text('INSERT INTO network_graph_devices(id,graph_id,device_id,parent_device_id) VALUES (18,17,18,17)'))
    db.session.commit()
    apply_sql_migrations(app)
    entry = db.session.get(NetworkGraphDevice, 18)
    assert entry.parent_device_id == 17 and entry.parent_confirmed is False and entry.inventory_device_id is None
    db.session.add(Device(id=17, organization_id=17, name='Explicit', type='router', location='Desk'))
    db.session.commit()
    entry.inventory_device_id = 17
    db.session.commit()
    db.session.execute(text('DELETE FROM devices WHERE id=17'))
    db.session.commit(); db.session.expire_all()
    assert db.session.get(NetworkGraphDevice, 18).inventory_device_id is None
