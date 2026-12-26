"""KKM policy and concurrency use synthetic registry and mock HTTP transport only."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
import time
import re

import httpx
import pytest
from cryptography.fernet import Fernet
from flask import Flask

from models import KKMAllowedDestination, KKMSecurityEvent, db
from templates.kkm import kkm_config as storage, kkm_networks as network, kkm_service as service


@pytest.fixture
def isolated(monkeypatch, tmp_path):
    app = Flask('kkm-policy')
    app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI=f'sqlite:///{tmp_path / "synthetic.db"}')
    db.init_app(app)
    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    monkeypatch.setattr(service, 'STATUS_CACHE', {})
    monkeypatch.setattr(service, 'IN_FLIGHT', {})
    monkeypatch.setattr(service, 'record_snapshot', lambda *args: None)
    monkeypatch.setattr(service, 'DEVICES_TOPOLOGY_CACHE', {})
    monkeypatch.setattr(service, 'DEVICES_CACHE_FILE', tmp_path / 'cache.json')
    with app.app_context():
        db.create_all()
        yield app


def sample(host='192.168.10.5', port=50578, scheme='http', oid='sample'):
    return dict(id=oid, city='Example', name='Synthetic', host=host, port=port,
                scheme=scheme, user='synthetic-user', password='synthetic-password')


def rule(cidr, port=50578, legacy=False, auto=False):
    db.session.add(KKMAllowedDestination(network=cidr, port=port, legacy_http=legacy, auto_repair=auto))
    db.session.commit()


@pytest.mark.parametrize('bad', ['127.0.0.1', '0.0.0.0/0', '169.254.169.254', '192.0.2.1', '224.0.0.1',
                                '8.8.8.0/24', '192.168.10.5/24', '192.168.0.0/8', '::1', 'localhost'])
def test_reject_special_or_unbounded_rules(bad):
    with pytest.raises(network.DestinationDenied):
        network.parse_network(bad)


def test_policy_and_transport_never_redirect_or_send_to_unapproved(isolated, monkeypatch):
    calls = []

    def handler(req):
        calls.append(req)
        return httpx.Response(302, headers={'location': 'http://127.0.0.1/leak'})
    with httpx.Client(transport=httpx.MockTransport(handler), trust_env=False, follow_redirects=False) as client:
        monkeypatch.setattr(network, 'CLIENT', client)
        obj = sample()
        with pytest.raises(network.DestinationDenied):
            network.equipment_request(obj, 'GET', '/Logs/')
        assert calls == []
        rule('192.168.10.5/32', legacy=True)
        for bad in (sample('127.0.0.1'), sample('localhost'), sample('192.168.10.6'), sample(port=80)):
            with pytest.raises(network.DestinationDenied):
                network.equipment_request(bad, 'GET', '/Logs/')
        with pytest.raises(network.DestinationDenied):
            network.equipment_request(obj, 'GET', '/UnitSettings/../RestartKkmservr')
        with pytest.raises(network.DestinationDenied):
            network.equipment_request(obj, 'POST', '/Execute', json={'Command': 'Restart'})
        assert calls == []
        response = network.equipment_request(obj, 'GET', '/Logs/')
        assert response.status_code == 302 and len(calls) == 1
        assert calls[0].url.host == '192.168.10.5' and calls[0].headers['authorization'].startswith('Basic ')
        public = sample('8.8.8.8')
        with pytest.raises(network.DestinationDenied):
            network.equipment_request(public, 'GET', '/Logs/')
        rule('8.8.8.8/32', legacy=True)
        assert network.equipment_request(public, 'GET', '/Logs/').status_code == 302
        assert len(calls) == 2
        with pytest.raises(network.DestinationDenied, match='Авторемонт'):
            network.equipment_request(public, 'POST', '/RestartKkmservr', operate=True, auto=True)
        assert len(calls) == 2


def test_single_row_and_no_read_writer_lock(isolated, monkeypatch):
    with storage.edit_objects() as objects:
        objects.extend([sample(oid='one'), sample(oid='two')])
    seen = []
    orig = storage._decrypted

    def track(row):
        seen.append(row.object_id)
        return orig(row)
    monkeypatch.setattr(storage, '_decrypted', track)
    monkeypatch.setattr(storage, '_locked_registry', lambda: pytest.fail('Ready reads must not take writer lock'))
    assert storage.get_object_by_id('two')['id'] == 'two'
    assert seen == ['two']
    assert storage.get_object_by_id('absent') is None
    assert seen == ['two']


def test_shared_inflight_and_cache_revoke(isolated, monkeypatch):
    rule('192.168.10.5/32', legacy=True)
    obj = sample()
    barrier = Barrier(5)
    lock = Lock()
    calls = []

    def poll(*args, **kwargs):
        with lock:
            calls.append(1)
        time.sleep(.15)
        return dict(id=obj['id'], online=True, devices=[])
    monkeypatch.setattr(service, 'check_single_object_sync', poll)

    def work(_):
        with isolated.app_context():
            barrier.wait(timeout=5)
            return service.get_cached_or_fetch_status(obj, force=True)
    with ThreadPoolExecutor(max_workers=5) as executor:
        results = list(executor.map(work, range(5)))
    assert len(calls) == 1 and all(result['online'] for result in results)
    assert service.get_cached_or_fetch_status(obj, force=True)['cached']
    db.session.query(KKMAllowedDestination).delete()
    db.session.commit()
    assert service.get_cached_or_fetch_status(obj)['blocked']
    assert len(calls) == 1


def test_old_auto_setting_never_implicitly_enables(monkeypatch, tmp_path):
    path = tmp_path / 'settings.json'
    path.write_text('{"auto_repair":true,"repair_method":"toggle_units"}')
    monkeypatch.setattr(storage, 'SETTINGS_FILE', path)
    result = storage.load_server_settings()
    assert result['auto_repair'] is False
    assert result['repair_method'] == 'reboot_server'


def test_admin_browser_routes_with_explicit_public_confirmation(logged_in_admin, monkeypatch):
    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    client = logged_in_admin
    obj = client.post('/kkm/api/objects', json=sample('8.8.8.8')).json['object']
    oid = obj['id']
    page = client.get('/kkm/security')
    assert page.status_code == 200 and '8.8.8.8' in page.text and 'synthetic-password' not in page.text
    assert 'synthetic-user' not in page.text
    with client.session_transaction() as session:
        csrf = session['browser_csrf_token']
    approval = re.search(r'name="object_id" value="([^"]+)"', page.text).group(1)
    payload = dict(csrf_token=csrf, object_id=approval, confirmed='1', confirmed_http='1')
    response = client.post('/kkm/security/approve-selected', data=payload)
    assert response.status_code == 400
    assert client.post('/kkm/security/approve-selected', data={**payload, 'object_id': oid, 'confirmed_public_http': '1'}).status_code == 409
    # The administrator must have seen the exact address, not just selected an ID.
    assert client.put(f'/kkm/api/objects/{oid}', json={'host': '8.8.4.4'}).status_code == 200
    assert client.post('/kkm/security/approve-selected', data={**payload, 'confirmed_public_http': '1'}).status_code == 409
    assert client.put(f'/kkm/api/objects/{oid}', json={'host': '8.8.8.8', 'password': 'synthetic-password'}).status_code == 200
    assert client.post('/kkm/security/approve-selected', data={**payload, 'confirmed_public_http': '1'}).status_code == 303
    calls = []

    def handler(request):
        calls.append(request)
        return httpx.Response(302, headers={'Location': 'http://127.0.0.1/redirect'})
    with httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False, trust_env=False) as mock:
        monkeypatch.setattr(network, 'CLIENT', mock)
        assert client.post(f'/kkm/api/object/{oid}/reboot').status_code == 403
        assert not calls
        assert client.post(f'/kkm/api/object/{oid}/reboot', headers={'X-KKM-CSRF': csrf}).status_code == 200
        assert len(calls) == 1 and calls[0].url.path == '/RestartKkmservr' and calls[0].method == 'POST'
        rule_id = KKMAllowedDestination.query.one().id
        assert not KKMAllowedDestination.query.one().auto_repair
        assert client.post(f'/kkm/security/{rule_id}/revoke', data={'csrf_token': csrf}).status_code == 303
        assert client.post(f'/kkm/api/object/{oid}/reboot', headers={'X-KKM-CSRF': csrf}).status_code == 403
        assert len(calls) == 1
    assert {event.result for event in KKMSecurityEvent.query.all()} >= {'created', 'requested', 'sent', 'revoked', 'denied'}
