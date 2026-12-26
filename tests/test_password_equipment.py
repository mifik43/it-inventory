import base64
import hashlib
import hmac
import time
from pathlib import Path
from io import BytesIO
import json
import re

import pandas as pd
from flask import session
from werkzeug.exceptions import Forbidden, NotFound
from excel_utils import export_any_type_to_exel, import_from_excel
from models import KnowledgeDiagram, VaultReadEvent
from templates.knowledge.articles.articles import bluprint_articles_routes

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from cryptography.hazmat.primitives import padding
from flask import Flask
from templates.auth.session_security import credential_stamp
import pytest
from jinja2 import ChoiceLoader, DictLoader

from migrate_password_vault import migrate
from models import db, Device, DeviceEquipment, Organization, PasswordEntry, PasswordFolder, PasswordHistory, User, UserRole
from templates.devices.devices import bluprint_devices_routes
from templates.password_manager.routes import password_bp
from templates.password_manager.crypto import encrypt_password, decrypt_password, vault_cipher
from templates.roles.database_roles import save_role
from templates.roles.permissions import Permissions, Role


@pytest.fixture()
def vault(monkeypatch):
    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    app = Flask('vault-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://',
                      REMOTE_DIAGNOSTIC_NETWORKS='192.0.2.0/24,2001:db8::/32')
    monkeypatch.setattr('templates.devices.remote_networks._resolve_addresses', lambda host: {'192.0.2.20'})
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader])
    db.init_app(app)
    app.register_blueprint(bluprint_articles_routes)
    app.register_blueprint(password_bp)
    app.register_blueprint(bluprint_devices_routes)
    with app.app_context():
        db.create_all()
        role = Role(None, 'technician', permissions={Permissions.articles_read, Permissions.devices_manage, Permissions.devices_read, Permissions.password_manager_manage, Permissions.password_manager_read, Permissions.remote_connect, Permissions.remote_diagnose, Permissions.remote_networks_manage})
        save_role(role, db=db.session)
        for i in (1, 2):
            db.session.add(Organization(id=i, name=f'org{i}'))
            db.session.add(User(id=i, username=f'u{i}', password_hash='unused', organization_id=i))
            db.session.add(UserRole(user_id=i, role_id=role.id))
            db.session.add(Device(id=i, name=f'D{i}', type='server', location='HQ', organization_id=i))
            db.session.add(PasswordFolder(id=i, name=f'folder{i}', organization_id=i))
            db.session.add(PasswordEntry(id=i, folder_id=i, name=f'Camera_{i}', tags='office', username='tech', password_encrypted=encrypt_password('vault-secret'), created_by=i))
        db.session.commit()
    client = app.test_client()
    with app.app_context(), client.session_transaction() as s:
        s['credential_stamp'] = credential_stamp(db.session.get(User, 1))
        s['user_id'] = 1
        from auth_fixture import fixture_login
        fixture_login(client, s)
    return app, client


def test_search_and_reveal(vault):
    _, client = vault
    result = client.get('/passwords/search', query_string={'q': 'camera_ OFFICE'})
    assert 'Camera_1' in result.text and 'Camera_2' not in result.text
    for path in ('/passwords/entry/1', '/passwords/entry/1/edit', '/passwords/history/1'):
        response = client.get(path)
        assert response.status_code == 200 and 'vault-secret' not in response.text
        assert response.cache_control.no_store
    headers = {'X-Vault-Action': 'reveal'}
    assert client.post('/passwords/entry/1/reveal').status_code == 403
    assert client.post('/passwords/entry/2/reveal', headers=headers).status_code == 404
    assert client.post('/passwords/entry/1/reveal', headers=headers).json == {'password': 'vault-secret'}


def test_folder_delete_is_superadmin_only(vault):
    app, client = vault
    # A user with password-manager manage permission is not automatically a superadmin.
    assert client.post('/passwords/folder/1/delete', data={'force': '1'}).status_code == 403
    assert client.post('/passwords/folders/bulk_delete',
                       data={'folder_ids': '1'}).status_code == 403
    response = client.get('/passwords/folders')
    assert 'Удалить папку' not in response.text

    with app.app_context():
        superadmin = Role(None, 'SuperAdmin', permissions={
            Permissions.password_manager_read, Permissions.password_manager_manage,
        })
        save_role(superadmin, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=superadmin.id))
        db.session.commit()

    response = client.get('/passwords/folders')
    assert 'Удалить папку' in response.text
    assert 'name="csrf_token"' in response.text
    with client.session_transaction() as browser_session:
        csrf_token = browser_session['browser_csrf_token']
    assert client.post('/passwords/folder/1/delete', data={
        'force': '1', 'csrf_token': csrf_token,
    }).status_code == 302
    with app.app_context():
        assert db.session.get(PasswordFolder, 1) is None


def test_legacy_admin_role_sees_folder_delete_button(vault):
    app, client = vault
    with app.app_context():
        admin = Role(None, 'admin', permissions={
            Permissions.password_manager_read, Permissions.password_manager_manage,
        })
        save_role(admin, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=admin.id))
        db.session.commit()

    response = client.get('/passwords/folders')
    assert 'Удалить папку' in response.text
    assert client.post('/passwords/folder/1/delete',
                       data={'force': '1'}).status_code == 302
    with app.app_context():
        assert db.session.get(PasswordFolder, 1) is None


def test_superadmin_can_delete_folder_from_other_organization(vault):
    app, client = vault
    with app.app_context():
        superadmin = Role(None, 'SuperAdmin', permissions={
            Permissions.password_manager_read,
            Permissions.password_manager_manage,
            Permissions.organizations_manage_all,
        })
        save_role(superadmin, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=superadmin.id))
        db.session.commit()

    response = client.post('/passwords/folder/2/delete', data={'force': '1'})

    assert response.status_code == 302
    with app.app_context():
        assert db.session.get(PasswordFolder, 2) is None
        assert db.session.get(PasswordEntry, 2) is None


def test_bulk_delete_parent_and_child_once(vault):
    app, client = vault
    with app.app_context():
        superadmin = Role(None, 'SuperAdmin', permissions={
            Permissions.password_manager_read,
            Permissions.password_manager_manage,
            Permissions.organizations_manage_all,
        })
        save_role(superadmin, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=superadmin.id))
        db.session.add(PasswordFolder(id=3, name='child', parent_id=2, organization_id=2))
        db.session.commit()

    response = client.post('/passwords/folders/bulk_delete',
                           data={'folder_ids': ['2', '3']})

    assert response.status_code == 302
    with app.app_context():
        assert db.session.get(PasswordFolder, 2) is None
        assert db.session.get(PasswordFolder, 3) is None


def test_equipment(vault):
    app, client = vault
    url = '/devices/1/equipment'
    client.get(url)
    with client.session_transaction() as browser_session:
        csrf_token = browser_session['equipment_connect_csrf']
    data = dict(kind='MikroTik', name='Office router', address='router.local', entry_id=2)
    assert client.post(url, data={**data, 'csrf_token': csrf_token}).status_code == 404
    assert client.get('/devices/2/equipment').status_code == 404
    data['entry_id'] = 1
    assert client.post(url, data={**data, 'csrf_token': csrf_token}).status_code == 302
    html = client.get(url).text
    assert 'Office router' in html and 'Camera_1' in html and 'vault-secret' not in html
    with app.app_context():
        item = DeviceEquipment.query.one()
        assert item.device.organization_id == 1 and item.entry_id == 1
    # Device rights alone never disclose a credential, even a previously linked one.
    from models import Permission
    with app.app_context():
        read = Permission.query.filter_by(name=Permissions.password_manager_read.value).one()
        read.roles.clear()
        db.session.commit()
    assert 'Camera_1' not in client.get(url).text
    assert client.post(url, data={**data, 'csrf_token': csrf_token}).status_code == 403
    assert client.post('/passwords/entry/1/reveal', headers={'X-Vault-Action': 'reveal'}).status_code == 403
    assert client.post(url + '/1/delete', data={'csrf_token': csrf_token}).status_code == 302
    with app.app_context():
        assert not DeviceEquipment.query.count() and db.session.get(PasswordEntry, 1)


def test_equipment_without_vault_entry_and_device_address_fallback(vault):
    app, client = vault
    with app.app_context():
        device = db.session.get(Device, 1)
        device.ip_address = '192.0.2.15'
        db.session.commit()
    client.get('/devices/1/equipment')
    with client.session_transaction() as browser_session:
        csrf_token = browser_session['equipment_connect_csrf']
    response = client.post('/devices/1/equipment', data={
        'kind': 'RDP', 'name': 'Office PC', 'address': '', 'entry_id': '',
        'csrf_token': csrf_token,
    })
    assert response.status_code == 302
    html = client.get('/devices/1/equipment').text
    assert '192.0.2.15' in html and 'Office PC' in html
    with app.app_context():
        item = DeviceEquipment.query.one()
        assert item.entry_id is None and item.address == ''


def test_equipment_rejects_non_visible_vault_entry(vault):
    _, client = vault
    client.get('/devices/1/equipment')
    with client.session_transaction() as browser_session:
        csrf_token = browser_session['equipment_connect_csrf']
    response = client.post('/devices/1/equipment', data={
        'kind': 'SSH', 'name': 'Other org server', 'address': 'host.example', 'entry_id': '2',
        'csrf_token': csrf_token,
    })
    assert response.status_code == 404


def test_equipment_is_readable_without_manage_permission(vault):
    app, client = vault
    with app.app_context():
        from models import Permission
        manage = Permission.query.filter_by(name=Permissions.devices_manage.value).one()
        manage.roles.clear()
        db.session.commit()
    response = client.get('/devices/1/equipment')
    assert response.status_code == 200
    assert 'Добавить оборудование' not in response.text


def _parse_direct_guac_url(location):
    from urllib.parse import parse_qs, urlsplit

    link = urlsplit(location)
    assert not link.query
    route, params = link.fragment.split('?', 1)
    assert route.startswith('/client/')
    identifier = route.rsplit('/', 1)[-1]
    decoded = base64.urlsafe_b64decode(identifier + '=' * (-len(identifier) % 4)).decode('ascii')
    name, kind, source = decoded.split('\0')
    assert kind == 'c' and source == 'json'
    values = parse_qs(params, keep_blank_values=True)
    assert values['token'] == ['']
    assert len(values['data']) == 1
    return name, values['data'][0]


def _decode_guac_payload(ciphertext, key_hex):
    key = bytes.fromhex(key_hex)
    decryptor = Cipher(algorithms.AES(key), modes.CBC(bytes(16))).decryptor()
    padded = decryptor.update(base64.b64decode(ciphertext)) + decryptor.finalize()
    unpadder = padding.PKCS7(algorithms.AES.block_size).unpadder()
    signed = unpadder.update(padded) + unpadder.finalize()
    signature, raw = signed[:32], signed[32:]
    assert hmac.compare_digest(signature, hmac.new(key, raw, hashlib.sha256).digest())
    return json.loads(raw)


def _launch_version(html, device_id, item_id):
    path = f'/devices/{device_id}/equipment/{item_id}/connect'
    form = html.split(f'action="{path}"', 1)
    if len(form) < 2:
        return ''
    match = re.search(r'name="profile_version" value="([a-f0-9]+)"', form[1].split('</form>', 1)[0])
    return match.group(1) if match else ''


def _post_equipment_connect(client, device_id, item_id, csrf_token=None):
    page = client.get(f'/devices/{device_id}/equipment').text
    with client.session_transaction() as browser_session:
        token = csrf_token if csrf_token is not None else browser_session.get('equipment_connect_csrf', '')
    return client.post(f'/devices/{device_id}/equipment/{item_id}/connect', data={
        'csrf_token': token, 'profile_version': _launch_version(page, device_id, item_id),
    })


def test_equipment_connect_issues_encrypted_single_connection(vault, monkeypatch):
    app, client = vault
    key_hex = '0123456789abcdef0123456789abcdef'
    monkeypatch.setattr('templates.devices.devices.time.time', lambda: 1_800_000_000)
    with app.app_context():
        app.config.update(
            GUACAMOLE_PUBLIC_URL='https://remote.example/guacamole/',
            GUACAMOLE_JSON_SECRET_KEY=key_hex,
        )
        db.session.add(DeviceEquipment(device_id=1, kind='SSH', name='SSH host', address='server.example', entry_id=1))
        db.session.commit()
    client.get('/devices/1/equipment')
    result = _post_equipment_connect(client, 1, 1)
    assert result.status_code == 303
    assert result.cache_control.no_store and result.headers['Referrer-Policy'] == 'no-referrer'
    location = result.headers['Location']
    assert 'vault-secret' not in location and 'tech' not in location
    from urllib.parse import urlsplit, parse_qs
    name, encrypted = _parse_direct_guac_url(location)
    payload = _decode_guac_payload(encrypted, key_hex)
    assert payload['expires'] == 1_800_000_060_000
    assert list(payload['connections']) == [name]
    connection = payload['connections'][name]
    assert connection['protocol'] == 'ssh'
    assert connection['parameters'] == {
        'hostname': '192.0.2.20', 'port': '22', 'username': 'tech', 'password': 'vault-secret',
    }
    with app.app_context():
        assert [(event.user_id, event.entry_id) for event in VaultReadEvent.query.all()] == [(1, 1)]


def test_equipment_connect_rejects_other_org_and_unknown_protocol(vault):
    app, client = vault
    with app.app_context():
        app.config.update(
            GUACAMOLE_PUBLIC_URL='https://remote.example/guacamole/',
            GUACAMOLE_JSON_SECRET_KEY='0123456789abcdef0123456789abcdef',
        )
        db.session.add(DeviceEquipment(device_id=1, kind='SSH', name='wrong org', address='host', entry_id=2))
        db.session.add(DeviceEquipment(device_id=1, kind='MikroTik', name='unsupported', address='host', entry_id=1))
        db.session.commit()
    client.get('/devices/1/equipment')
    assert _post_equipment_connect(client, 1, 1).status_code == 404
    assert _post_equipment_connect(client, 1, 2).status_code == 400


def test_equipment_connect_fails_closed_when_unconfigured(vault):
    app, client = vault
    with app.app_context():
        db.session.add(DeviceEquipment(device_id=1, kind='SSH', name='SSH host', address='server.example', entry_id=1))
        db.session.commit()
    client.get('/devices/1/equipment')
    assert _post_equipment_connect(client, 1, 1).status_code == 503


def test_equipment_connect_requires_valid_csrf_token(vault):
    app, client = vault
    with app.app_context():
        app.config.update(
            GUACAMOLE_PUBLIC_URL='https://remote.example/guacamole/',
            GUACAMOLE_JSON_SECRET_KEY='0123456789abcdef0123456789abcdef',
        )
        db.session.add(DeviceEquipment(device_id=1, kind='SSH', name='SSH host', address='server.example', entry_id=1))
        db.session.commit()
    client.get('/devices/1/equipment')
    assert client.post('/devices/1/equipment/1/connect').status_code == 400
    assert _post_equipment_connect(client, 1, 1, csrf_token='forged-token').status_code == 400
    with app.app_context():
        assert VaultReadEvent.query.count() == 0


def test_vault_key_configuration(monkeypatch):
    monkeypatch.delenv('PASSWORD_VAULT_KEY', raising=False)
    with pytest.raises(ValueError, match='Не задан PASSWORD_VAULT_KEY'):
        vault_cipher()

    monkeypatch.setenv('PASSWORD_VAULT_KEY', 'not-a-fernet-key')
    with pytest.raises(ValueError, match='Некорректный PASSWORD_VAULT_KEY'):
        vault_cipher()

    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    assert vault_cipher()


def test_atomic_migration(vault, monkeypatch):
    app, _ = vault
    monkeypatch.setenv('PASSWORD_MANAGER_KEY', 'old-test-key')
    monkeypatch.setenv('PASSWORD_MANAGER_SALT', 'salt')
    key = hashlib.pbkdf2_hmac('sha256', b'old-test-key', b'salt', 100000)
    iv = b'x' * 16
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    legacy = base64.b64encode(iv + enc.update(b'test' + bytes([12])*12) + enc.finalize()).decode()
    with app.app_context():
        entry = db.session.get(PasswordEntry, 1)
        entry.password_encrypted = legacy
        row = PasswordHistory(entry_id=1, changed_by=1, old_password_encrypted='damaged')
        db.session.add(row)
        db.session.commit()
        with pytest.raises(ValueError):
            migrate(True)
        assert entry.password_encrypted == legacy
        row.old_password_encrypted = legacy
        db.session.commit()
        assert migrate() == 2 and entry.password_encrypted == legacy
        assert migrate(True) == 2 and migrate() == 0
        assert decrypt_password(row.old_password_encrypted) == decrypt_password(entry.password_encrypted) == 'test'
        with pytest.raises(ValueError):
            decrypt_password(entry.password_encrypted[:-10])
        monkeypatch.delenv('PASSWORD_VAULT_KEY')
        with pytest.raises(ValueError):
            encrypt_password('never use a default')


def test_excel_scope(vault):
    app, _ = vault
    def workbook(orgs):
        rows = [{'name': f'New{i}', 'type': 'router', 'location': 'HQ', 'organization_id': org} for i, org in enumerate(orgs)]
        buf = BytesIO()
        pd.DataFrame(rows).to_excel(buf, index=False)
        buf.seek(0)
        return buf

    with app.test_request_context('/'):
        session.update(user_id=1, current_org_id='all', credential_stamp=credential_stamp(db.session.get(User, 1)))
        from templates.auth.login_sessions import issue_session
        issue_session(session["user_id"], session)
        db.session.commit()
        kind = 'devices.devices'
        _, output = export_any_type_to_exel(kind)
        assert pd.read_excel(output)['name'].tolist() == ['D1']
        ok, _ = import_from_excel(workbook([1, 2]), kind)
        assert not ok and Device.query.count() == 2
        ok, _ = import_from_excel(workbook([None]), kind)
        assert not ok
        with pytest.raises(Forbidden):
            export_any_type_to_exel('providers.providers')
        with pytest.raises(Forbidden):
            import_from_excel(workbook([1]), 'providers.providers')
        with pytest.raises(NotFound):
            export_any_type_to_exel('unlisted')
        session['current_org_id'] = 1
        ok, _ = import_from_excel(workbook([None]), kind)
        assert ok and Device.query.filter_by(name='New0').one().organization_id == 1
        session['current_org_id'] = 2
        with pytest.raises(Forbidden):
            export_any_type_to_exel(kind)


def test_vault_audit_and_diagram(vault):
    app, client = vault
    with app.app_context():
        db.session.add(KnowledgeDiagram(id=1, title='map', created_by=1, organization_id=1,
            data=json.dumps({'nodes': [{'id': 'mine', 'password_entry_id': 1}, {'id': 'other', 'password_entry_id': 2}]})))
        db.session.commit()
    headers = {'X-Vault-Action': 'reveal'}
    root = '/diagrams/1/node/'
    assert client.get(root + 'mine/password').status_code == 405
    assert client.post(root + 'other/password', headers=headers).status_code == 404
    reply = client.post(root + 'mine/password', headers=headers)
    assert reply.cache_control.no_store and reply.json['password'] == 'vault-secret'
    assert client.post('/passwords/entry/1/reveal', headers=headers).status_code == 200
    with app.app_context():
        assert [(e.user_id, e.entry_id) for e in VaultReadEvent.query.all()] == [(1, 1), (1, 1)]
        assert set(VaultReadEvent.__table__.columns.keys()) == {'id', 'user_id', 'entry_id', 'issued_at'}


@pytest.mark.parametrize('protocol,port,host,login,identity', [
    ('SSH', '2222', 'server.local', 'operator', 'server.local ssh-ed25519 AAAA'),
    ('RDP', '3390', '192.0.2.1', r'OFFICE\operator', 'AB' * 32),
    ('VNC', '5901', '2001:db8::1', 'operator', ''),
])
def test_browser_connect_from_card(vault, protocol, port, host, login, identity):
    from urllib.parse import urlsplit, parse_qs
    from templates.inventory.routes import inventory_bp

    app, client = vault
    app.register_blueprint(inventory_bp)
    key = '0123456789abcdef0123456789abcdef'
    app.config.update(GUACAMOLE_PUBLIC_URL='https://gateway.example/guacamole/', GUACAMOLE_JSON_SECRET_KEY=key)
    with app.app_context():
        device = db.session.get(Device, 1)
        device.name = 'Кассовый сервер'
        device.ip_address = host
        db.session.get(PasswordEntry, 1).username = login
        db.session.commit()
    assert 'Добавить подключение' in client.get('/devices/1/equipment').text
    with client.session_transaction() as state:
        csrf = state['equipment_connect_csrf']
    result = client.post('/devices/1/equipment', data={
        'kind': protocol, 'name': 'Администрирование', 'port': port, 'entry_id': 1,
        'server_identity': identity, 'csrf_token': csrf,
    })
    assert result.status_code == 302
    for page in ('/devices/1/equipment', '/inventory/d/1', '/devices/1/card'):
        html = client.get(page).text
        assert 'Подключиться · ' + protocol in html and 'target="_blank"' in html
        assert 'vault-secret' not in html and 'Администрирование' in html
    response = _post_equipment_connect(client, 1, 1)
    assert response.status_code == 303
    link = urlsplit(response.location)
    assert link.netloc == 'gateway.example' and link.path == '/guacamole/'
    route_name, encrypted = _parse_direct_guac_url(response.location)
    payload = _decode_guac_payload(encrypted, key)
    (name, spec), = payload['connections'].items()
    assert name == route_name and name.isascii() and 'IT-000001' in name and spec['protocol'] == protocol.lower()
    params = spec['parameters']
    assert params['hostname'] == ('192.0.2.20' if host == 'server.local' else host) and params['port'] == port and params['username'] == 'operator'
    assert params['password'] == 'vault-secret' and 'ignore-cert' not in params
    if protocol == 'RDP':
        assert params['domain'] == 'OFFICE'
        assert params['cert-fingerprints'] == 'sha256:' + ':'.join(['ab'] * 32)
    elif protocol == 'SSH':
        assert params['host-key'] == identity


def test_remote_validation_and_vault_module(vault):
    from models import ModuleSettings

    app, client = vault
    path = '/devices/1/equipment'
    client.get(path)
    with client.session_transaction() as state:
        csrf = state['equipment_connect_csrf']
    data = dict(kind='RDP', name='Remote', address='server.example', entry_id=1, csrf_token=csrf)
    for invalid in [dict(address='user:pass@host'), dict(address='https://host'),
                    dict(port='65536'), dict(port='0'), dict(port='abc'), dict(server_identity='bad')]:
        assert client.post(path, data={**data, **invalid}).status_code == 400
    assert client.post(path, data={**data, 'address': '[2001:db8::2]:3388'}).status_code == 302
    with app.app_context():
        item = DeviceEquipment.query.one()
        assert (item.address, item.port) == ('2001:db8::2', 3388)
        db.session.add(ModuleSettings(module_key='password_manager', display_name='Vault', is_enabled=False))
        db.session.commit()
    assert 'Camera_1' not in client.get(path).text
    assert client.post(path, data=data).status_code == 403
    assert _post_equipment_connect(client, 1, 1).status_code == 403
    with app.app_context():
        assert VaultReadEvent.query.count() == 0


def _grant_folder_admin(app, *, global_scope=False):
    with app.app_context():
        permissions = {Permissions.password_manager_read, Permissions.password_manager_manage}
        if global_scope:
            permissions.add(Permissions.organizations_manage_all)
        role = Role(None, 'admin', permissions=permissions)
        save_role(role, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=role.id))
        db.session.commit()


def _folder_csrf(client):
    response = client.get('/passwords/folders')
    assert response.status_code == 200
    with client.session_transaction() as state:
        return state['browser_csrf_token']


def test_assign_unassigned_folder_enables_existing_ssh_profile(vault):
    app, client = vault
    _grant_folder_admin(app, global_scope=True)
    app.config.update(GUACAMOLE_PUBLIC_URL='https://gateway.example/guacamole/',
                      GUACAMOLE_JSON_SECRET_KEY='0123456789abcdef0123456789abcdef')
    with app.app_context():
        folder = db.session.get(PasswordFolder, 1)
        folder.organization_id = None
        db.session.add(DeviceEquipment(device_id=1, kind='SSH', name='Remote host',
                                      address='server.example', entry_id=1))
        db.session.commit()
        original_ciphertext = db.session.get(PasswordEntry, 1).password_encrypted
    token = _folder_csrf(client)
    assert 'Изменить организацию' in client.get('/passwords/folders').text
    html = client.get('/devices/connections').text
    assert 'Папке с учётной записью не назначена организация' in html
    assert 'Подключиться · SSH' in html and 'action="/devices/1/equipment/1/connect"' not in html
    assert _post_equipment_connect(client, 1, 1).status_code == 404
    response = client.post('/passwords/folder/1/move', data={
        'organization_id': '1', 'csrf_token': token,
    })
    assert response.status_code == 302
    with app.app_context():
        assert db.session.get(PasswordFolder, 1).organization_id == 1
        assert db.session.get(PasswordEntry, 1).password_encrypted == original_ciphertext
        assert db.session.get(DeviceEquipment, 1).entry_id == 1
    assert 'Подключиться · SSH' in client.get('/devices/connections').text
    assert _post_equipment_connect(client, 1, 1).status_code == 303


def test_move_requires_live_role_scope_and_csrf(vault):
    app, client = vault
    token = _folder_csrf(client)
    path = '/passwords/folder/1/move'
    data = {'organization_id': '1', 'csrf_token': token}
    # A legacy signed session role must not authorize the mutation.
    with client.session_transaction() as state:
        state['role'] = 'superadmin'
    assert client.post(path, data=data).status_code == 403
    _grant_folder_admin(app)
    assert client.post(path, data={'organization_id': '1'}).status_code == 400
    assert client.post(path, data={**data, 'csrf_token': 'bad'}).status_code == 400
    assert client.post(path, data={**data, 'organization_id': 'invalid'}).status_code == 403
    assert client.post(path, data={'csrf_token': token}).status_code == 400
    assert client.post(path, data={**data, 'organization_id': '2'}).status_code == 403
    assert client.post('/passwords/folder/2/move', data=data).status_code == 403
    with app.app_context():
        assert db.session.get(PasswordFolder, 1).organization_id == 1
        assert db.session.get(PasswordFolder, 2).organization_id == 2


def test_recursive_assignment_is_atomic_and_optional(vault):
    app, client = vault
    _grant_folder_admin(app)
    with app.app_context():
        db.session.get(PasswordFolder, 2).parent_id = 1
        db.session.get(PasswordFolder, 1).organization_id = None
        db.session.commit()
    data = {'organization_id': '1', 'csrf_token': _folder_csrf(client)}
    path = '/passwords/folder/1/move'
    assert client.post(path, data={**data, 'move_children': '1'}).status_code == 403
    with app.app_context():
        assert db.session.get(PasswordFolder, 1).organization_id is None
        assert db.session.get(PasswordFolder, 2).organization_id == 2
    assert client.post(path, data=data).status_code == 302
    with app.app_context():
        assert db.session.get(PasswordFolder, 1).organization_id == 1
        assert db.session.get(PasswordFolder, 2).organization_id == 2
        role = Role(None, 'global scope', permissions={Permissions.organizations_manage_all})
        save_role(role, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=role.id))
        db.session.commit()
    # Parent already assigned; children still need to move.
    assert client.post(path, data={**data, 'move_children': '1'}).status_code == 302
    with app.app_context():
        assert db.session.get(PasswordFolder, 2).organization_id == 1
        assert db.session.get(PasswordFolder, 2).parent_id == 1


def test_create_and_import_choose_explicit_organization(vault):
    app, client = vault
    _grant_folder_admin(app, global_scope=True)
    token = _folder_csrf(client)
    data = {'name': 'New folder', 'csrf_token': token}
    assert client.post('/passwords/folder/add', data=data).status_code == 400
    assert client.post('/passwords/folder/add', data={**data, 'organization_id': '999'}).status_code == 403
    assert client.post('/passwords/folder/add', data={**data, 'organization_id': '2'}).status_code == 302
    payload = {'type': 'folder', 'name': 'Imported folder',
               'entries': [{'type': 'password', 'name': 'Test login', 'password': 'synthetic-only'}]}
    result = client.post('/passwords/import/bearpass', data={
        'organization_id': '2', 'csrf_token': token,
        'file': (BytesIO(json.dumps(payload).encode()), 'test.json'),
    })
    assert result.status_code == 302
    with app.app_context():
        assert PasswordFolder.query.filter_by(name='New folder').one().organization_id == 2
        folder = PasswordFolder.query.filter_by(name='Imported folder').one()
        assert folder.organization_id == 2
        assert decrypt_password(folder.entries.one().password_encrypted) == 'synthetic-only'


def test_reassign_changes_org_view_access_but_preserves_explicit_grants(vault):
    from models import PasswordAccess

    app, client = vault
    _grant_folder_admin(app, global_scope=True)
    with app.app_context():
        # User 1 can see the folder as administrator but is not the entry's author.
        entry = db.session.get(PasswordEntry, 1)
        entry.created_by = 2
        db.session.add(PasswordAccess(entry_id=1, user_id=1, can_view=True))
        db.session.commit()
    assert client.post('/passwords/folder/1/move', data={
        'organization_id': '2', 'csrf_token': _folder_csrf(client),
    }).status_code == 302
    with app.app_context():
        assert db.session.get(PasswordFolder, 1).organization_id == 2
        assert PasswordAccess.query.filter_by(entry_id=1, user_id=1, can_view=True).count() == 1
        db.session.delete(PasswordAccess.query.filter_by(entry_id=1, user_id=1).one())
        db.session.commit()
    assert client.post('/passwords/entry/1/reveal', headers={'X-Vault-Action': 'reveal'}).status_code == 404
    with app.app_context(), client.session_transaction() as state:
        state.clear()
        state['user_id'] = 2
        state['credential_stamp'] = credential_stamp(db.session.get(User, 2))
        from auth_fixture import fixture_login
        fixture_login(client, state)
    assert client.get('/passwords/entry/1').status_code == 200


def test_local_admin_cannot_claim_another_users_unassigned_folder(vault):
    app, client = vault
    _grant_folder_admin(app)
    with app.app_context():
        db.session.get(PasswordFolder, 2).organization_id = None
        db.session.commit()
    token = _folder_csrf(client)
    assert 'id="moveFolderModal2"' not in client.get('/passwords/folders').text
    assert client.post('/passwords/folder/2/move', data={
        'organization_id': '1', 'csrf_token': token,
    }).status_code == 403
    with app.app_context():
        assert db.session.get(PasswordFolder, 2).organization_id is None


def test_disabled_inventory_module_blocks_generic_excel(vault):
    from models import ModuleSettings
    app, _ = vault
    with app.test_request_context('/'):
        session.update(user_id=1, current_org_id=1,
                       credential_stamp=credential_stamp(db.session.get(User, 1)))
        from templates.auth.login_sessions import issue_session
        issue_session(session['user_id'], session)
        db.session.add(ModuleSettings(module_key='devices', display_name='Devices', is_enabled=False))
        db.session.commit()
        with pytest.raises(NotFound):
            export_any_type_to_exel('devices.devices')
        with pytest.raises(NotFound):
            import_from_excel(BytesIO(), 'devices.devices')
