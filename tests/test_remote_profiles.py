"""Remote profile regressions: synthetic credentials only, never connect to a real device."""
from io import BytesIO
import re
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import BestAvailableEncryption, Encoding, NoEncryption, PrivateFormat
import pytest

from models import Device, DeviceEquipment, PasswordEntry, PasswordHistory, VaultReadEvent, db
from templates.devices.remote import target, normalized_options, profile_parameters, identity_options
from templates.password_manager.crypto import decrypt_password, encrypt_password
from tests.test_password_equipment import vault, _decode_guac_payload, _launch_version, _parse_direct_guac_url, _post_equipment_connect

SECRET = '0123456789abcdef0123456789abcdef'
GATEWAY = 'https://gateway.example/guacamole/'


def csrf(client, name='equipment_connect_csrf'):
    with client.session_transaction() as session:
        return session[name]


@pytest.fixture
def ready(vault):
    app, client = vault
    app.config.update(GUACAMOLE_PUBLIC_URL=GATEWAY, GUACAMOLE_JSON_SECRET_KEY=SECRET)
    with app.app_context():
        db.session.get(Device, 1).ip_address = 'server.example'
        db.session.commit()
    client.get('/devices/1/equipment')
    return app, client


def add(client, **options):
    return client.post('/devices/1/equipment', data={
        'kind':'SSH', 'name':'Shell', 'entry_id':'1', 'csrf_token':csrf(client), **options,
    })


def decoded(response):
    assert response.status_code == 303, response.text
    name, encrypted = _parse_direct_guac_url(response.location)
    payload = _decode_guac_payload(encrypted, SECRET)
    assert list(payload['connections']) == [name]
    return payload['connections'][name]


@pytest.mark.parametrize('kind,options,expected', [
    ('SSH', {'opt_timeout':'25','opt_ssh_keepalive':'15','opt_ssh_font':'14','opt_clipboard':'blocked'},
     {'timeout':'25','server-alive-interval':'15','font-size':'14','disable-copy':'true','disable-paste':'true'}),
    ('RDP', {'opt_rdp_security':'nla','opt_rdp_resize':'display-update','opt_rdp_depth':'16',
             'opt_rdp_width':'1920','opt_rdp_height':'1080','opt_rdp_layout':'failsafe','opt_rdp_audio':'off'},
     {'security':'nla','resize-method':'display-update','color-depth':'16','width':'1920','height':'1080',
      'server-layout':'failsafe','disable-audio':'true'}),
    ('VNC', {'opt_vnc_mode':'view','opt_vnc_cursor':'remote','opt_vnc_depth':'16','opt_vnc_resize':'fixed'},
     {'read-only':'true','cursor':'remote','color-depth':'16','disable-display-resize':'true','disable-paste':'true'}),
])
def test_protocol_specific_profile_is_passed_to_guacamole(ready, kind, options, expected):
    app, client = ready
    assert add(client, kind=kind, **options).status_code == 302
    page = client.get('/devices/connections').text
    assert f'Подключиться · {kind}' in page and 'Готов к запуску' in page
    assert 'vault-secret' not in page
    spec = decoded(_post_equipment_connect(client, 1, 1))
    assert spec['protocol'] == kind.lower()
    assert spec['parameters'] == {'hostname':'server.example',
                                  'port':str({'SSH':22,'RDP':3389,'VNC':5900}[kind]),
                                  'username':'tech','password':'vault-secret',**expected}
    assert 'ignore-cert' not in spec['parameters'] and 'disable-auth' not in spec['parameters']
    with app.app_context():
        item = DeviceEquipment.query.one()
        assert item.remote_options and 'vault-secret' not in str(item.remote_options)
        assert VaultReadEvent.query.count() == 1


@pytest.mark.parametrize('kind,options', [
    ('SSH', {'opt_ignore-cert':'true'}), ('SSH', {'opt_vnc_mode':'view'}),
    ('SSH', {'opt_ssh_keepalive':'1'}), ('SSH', {'opt_timeout':'999'}),
    ('RDP', {'opt_rdp_security':'rdp'}), ('RDP', {'opt_rdp_width':'1920'}),
    ('RDP', {'opt_rdp_height':'999999','opt_rdp_width':'1920'}),
    ('VNC', {'opt_vnc_mode':'unknown'}), ('VNC', {'opt_reverse-connect':'true'}),
])
def test_invalid_or_unapproved_options_rejected(ready, kind, options):
    app, client = ready
    assert add(client, kind=kind, **options).status_code == 400
    with app.app_context():
        assert DeviceEquipment.query.count() == 0


def test_edit_profile_keeps_id_and_prevents_stale_launch_or_edit(ready):
    app, client = ready
    assert add(client, opt_ssh_keepalive='15').status_code == 302
    page = client.get('/devices/1/equipment').text
    launch_token = _launch_version(page, 1, 1)
    assert launch_token and 'Редактировать' in page
    path = '/devices/1/equipment/1/edit'
    edit = client.get(path).text
    version = re.search(r'name="profile_version" value="([a-f0-9]+)"', edit)[1]
    assert version == launch_token
    fields = dict(kind='RDP', name='Desktop', address='desktop.example', port='3390',
                  entry_id='1', opt_rdp_security='nla', csrf_token=csrf(client), profile_version=version)
    assert client.post(path, data={**fields,'csrf_token':'bad'}).status_code == 400
    assert client.post(path, data={**fields,'entry_id':'2'}).status_code == 404
    assert client.post(path, data=fields).status_code == 302
    assert client.post(path, data=fields).status_code == 409
    assert client.post('/devices/1/equipment/1/connect', data={'csrf_token':csrf(client),
                       'profile_version':launch_token}).status_code == 409
    assert client.post('/devices/1/equipment/1/connect', data={'csrf_token':csrf(client)}).status_code == 409
    with app.app_context():
        assert VaultReadEvent.query.count() == 0
        item = DeviceEquipment.query.one()
        assert item.id == 1 and item.name == 'Desktop' and item.kind == 'RDP'
        assert item.remote_options == {'rdp_security':'nla'}
    assert decoded(_post_equipment_connect(client, 1, 1))['parameters']['port'] == '3390'


def test_device_address_change_invalidates_launch_and_viewer_cannot_edit(ready):
    app, client = ready
    assert add(client).status_code == 302
    old = _launch_version(client.get('/devices/1/equipment').text, 1, 1)
    with app.app_context():
        db.session.get(Device, 1).ip_address = 'changed.example'
        db.session.commit()
    assert client.post('/devices/1/equipment/1/connect', data={'csrf_token':csrf(client),
                       'profile_version':old}).status_code == 409
    assert decoded(_post_equipment_connect(client, 1, 1))['parameters']['hostname'] == 'changed.example'
    assert client.get('/devices/2/equipment/1/edit').status_code == 404
    with app.app_context():
        from models import Permission
        from templates.roles.permissions import Permissions
        permission = Permission.query.filter_by(name=Permissions.devices_manage.value).one()
        permission.roles.clear()
        db.session.commit()
    assert client.get('/devices/1/equipment/1/edit').status_code == 403
    assert 'Редактировать' not in client.get('/devices/connections').text


def test_corrupt_storage_options_fail_closed(ready):
    app, client = ready
    assert add(client).status_code == 302
    with app.app_context():
        DeviceEquipment.query.one().remote_options = {'ignore-cert':'true'}
        db.session.commit()
    assert 'не поддерживается' in client.get('/devices/1/equipment').text
    assert _post_equipment_connect(client, 1, 1).status_code == 400
    with app.app_context():
        assert not VaultReadEvent.query.count()


@pytest.mark.parametrize('encrypted',[False,True])
def test_uploaded_ssh_private_key_remains_encrypted_and_launches_without_password(ready, encrypted):
    app, client = ready
    enc = BestAvailableEncryption(b'synthetic-passphrase') if encrypted else NoEncryption()
    key = Ed25519PrivateKey.generate().private_bytes(Encoding.PEM,PrivateFormat.OpenSSH,enc)
    path = '/passwords/entry/add/1'
    assert client.get(path).status_code == 200
    fields = {'name':'Synthetic SSH identity','username':'operator',
              'csrf_token':csrf(client,'browser_csrf_token')}
    assert client.post(path,data={**fields,'ssh_private_key':(BytesIO(key),'id_fixture'),'csrf_token':'bad'}).status_code==400
    assert client.post(path,data={**fields,'ssh_private_key':(BytesIO(b'invalid'),'id_fixture')}).status_code==400
    assert client.post(path,data={**fields,'ssh_private_key':(BytesIO(key),'id_fixture'),'password':'conflict'}).status_code==400
    assert client.post(path,data={**fields,'ssh_private_key':(BytesIO(key),'id_fixture')}).status_code==302
    with app.app_context():
        row=PasswordEntry.query.filter_by(name=fields['name']).one()
        entry_id=row.id
        assert row.password_encrypted.startswith('v2:') and 'PRIVATE KEY' not in row.password_encrypted
        assert decrypt_password(row.password_encrypted)==key.decode()
        assert not row.attachments
    assert add(client,entry_id=str(entry_id),opt_ssh_auth='key').status_code==302
    assert 'SSH-ключ' in client.get('/devices/connections').text
    response=_post_equipment_connect(client,1,1)
    spec=decoded(response)
    assert spec['parameters']['private-key']==key.decode() and spec['parameters']['username']=='operator'
    assert 'password' not in spec['parameters'] and 'passphrase' not in spec['parameters']
    assert 'PRIVATE KEY' not in response.location
    assert key.decode() not in client.get(f'/passwords/entry/{entry_id}').text


def test_key_rotation_and_wrong_auth_fail_closed(ready):
    app, client=ready
    key=Ed25519PrivateKey.generate().private_bytes(Encoding.PEM,PrivateFormat.OpenSSH,NoEncryption())
    client.get('/passwords/entry/1/edit')
    assert client.post('/passwords/entry/1/edit',data={
        'name':'Camera_1','username':'operator','csrf_token':csrf(client,'browser_csrf_token'),
        'ssh_private_key':(BytesIO(key),'id_fixture'),
    }).status_code==302
    with app.app_context():
        assert decrypt_password(db.session.get(PasswordEntry,1).password_encrypted)==key.decode()
        assert PasswordHistory.query.count()==1
    assert add(client,kind='RDP').status_code==302
    assert _post_equipment_connect(client,1,1).status_code==400
    assert add(client,opt_ssh_auth='key').status_code==302
    assert decoded(_post_equipment_connect(client,1,2))['parameters']['private-key']==key.decode()
    with app.app_context():
        assert VaultReadEvent.query.count()==1


def test_literal_credentials_and_oversize_launch(ready):
    app, client=ready
    with app.app_context():
        entry=db.session.get(PasswordEntry,1)
        entry.username=r'OFFICE\operator'
        entry.password_encrypted=encrypt_password('literal-${GUAC_USERNAME}')
        db.session.commit()
    assert add(client,kind='RDP').status_code==302
    params=decoded(_post_equipment_connect(client,1,1))['parameters']
    assert params['domain']=='OFFICE' and params['username']=='operator'
    assert params['password']=='literal-$${GUAC_USERNAME}'
    with app.app_context():
        db.session.get(PasswordEntry,1).password_encrypted=encrypt_password('x'*8000)
        db.session.commit()
    result=_post_equipment_connect(client,1,1)
    assert result.status_code==400 and not result.location
    with app.app_context():
        assert VaultReadEvent.query.count()==1


def test_endpoint_and_identity_normalization():
    from ipaddress import ip_address
    host, port = target('[::ffff:192.0.2.1]:2222', None, 'ssh')
    assert ip_address(host) == ip_address('::ffff:192.0.2.1') and port == 2222
    assert target('Example.ORG',None,'rdp')==('example.org',3389)
    for addr,port in [('host',0),('host:22',22),('[example.org]',None),('[192.0.2.1]',None),('host:',None)]:
        with pytest.raises(ValueError):
            target(addr,port,'ssh')
    assert identity_options('rdp','SHA256 Fingerprint='+'AB:'*31+'AB')['cert-fingerprints']=='sha256:'+':'.join(['ab']*32)
    assert identity_options('ssh','server.example ssh-ed25519 AAAA comment')['host-key']=='server.example ssh-ed25519 AAAA'
    assert profile_parameters('rdp',None)=={}
    with pytest.raises(ValueError):
        normalized_options('ssh',{'ignore-cert':'true'})


def test_remote_csrf_uses_browser_token(ready):
    _,client=ready
    assert csrf(client)==csrf(client,'browser_csrf_token')


def test_find_inventory_ip_without_remote_profile_create_from_link(ready):
    app, client = ready
    with app.app_context():
        device = db.session.get(Device, 1)
        device.ip_address = '192.0.2.179'
        db.session.add(DeviceEquipment(device_id=1, kind='MikroTik', name='Router link',
                                       address='192.0.2.179', entry_id=1))
        db.session.commit()
    page = client.get('/devices/connections?q=192.0.2.179').text
    assert 'Устройства для настройки' in page and 'Router link' in page
    assert 'Учётная запись доступна' in page and 'Настроить на основе оборудования' in page
    assert '/connect"' not in page and 'vault-secret' not in page and 'Camera_2' not in page
    form = client.get('/devices/1/equipment?start_protocol=ssh&source_equipment=1').text
    assert 'Подставлены доступные параметры' in form
    assert 'name="address" maxlength="255" value="192.0.2.179"' in form
    assert re.search(r'<option value="1"\s+selected>Camera_1', form)
    assert 'vault-secret' not in form
    assert add(client, name='SSH router', address='192.0.2.179').status_code == 302
    page = client.get('/devices/connections?q=192.0.2.179').text
    assert 'SSH router' in page and 'Подключиться · SSH' in page
    assert 'Router link' not in page
    rdp = client.get('/devices/connections?q=192.0.2.179&protocol=rdp').text
    assert 'Нужно настроить' in rdp and 'start_protocol=rdp' in rdp and 'Подключиться · RDP' not in rdp
    assert decoded(_post_equipment_connect(client, 1, 2))['parameters']['hostname'] == '192.0.2.179'


def test_generic_equipment_address_and_foreign_vault_cannot_leak(ready):
    app, client = ready
    with app.app_context():
        db.session.get(Device, 1).ip_address = None
        db.session.get(Device, 2).ip_address = '198.51.100.55'
        db.session.add_all([
            DeviceEquipment(id=1, device_id=1, kind='Camera', name='Local equipment', address='192.0.2.88', entry_id=2),
            DeviceEquipment(id=2, device_id=2, kind='Router', name='Foreign equipment', address='198.51.100.55', entry_id=2),
        ])
        db.session.commit()
    result = client.get('/devices/connections?q=192.0.2.88').text
    assert 'Local equipment' in result and 'Нет доступной записи' in result
    assert 'Camera_2' not in result and 'vault-secret' not in result
    form=client.get('/devices/1/equipment?source_equipment=1&start_protocol=vnc').text
    assert '192.0.2.88' in form and 'Camera_2' not in form
    assert not re.search(r'<option value="2"\s+selected>Camera_2',form)
    assert client.get('/devices/1/equipment?source_equipment=2').status_code==404
    assert 'Foreign equipment' not in client.get('/devices/connections?scope=all&q=198.51.100.55').text


def test_search_can_expand_to_all_authorized_organizations(ready):
    app, client = ready
    with app.app_context():
        from templates.roles.database_roles import save_role
        from templates.roles.permissions import Permissions, Role
        from models import UserRole
        db.session.get(Device, 2).ip_address = '203.0.113.12'
        role = Role(None, 'global-discovery-test', permissions={Permissions.organizations_manage_all})
        save_role(role, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=role.id))
        db.session.commit()
    with client.session_transaction() as state:
        state['current_org_id'] = 1
    selected=client.get('/devices/connections?q=203.0.113.12').text
    assert 'Искать во всех доступных организациях' in selected and 'Нужно настроить' not in selected
    expanded=client.get('/devices/connections?q=203.0.113.12&scope=all').text
    assert 'Нужно настроить' in expanded and '/devices/2/equipment' in expanded
    with client.session_transaction() as state:
        assert state['current_org_id']==1



def test_search_by_linked_vault_url_only_when_authorized_same_org(ready):
    app, client = ready
    with app.app_context():
        db.session.get(Device, 1).ip_address = None
        db.session.get(PasswordEntry, 1).url = 'https://192.0.2.41/private/path'
        db.session.get(PasswordEntry, 2).url = 'https://192.0.2.42/private/path'
        db.session.add_all([DeviceEquipment(id=1, device_id=1, kind='Router', name='Vault host', entry_id=1),
                            DeviceEquipment(id=2, device_id=1, kind='Router', name='Forbidden host', entry_id=2)])
        db.session.commit()
    found=client.get('/devices/connections?q=192.0.2.41').text
    assert 'Vault host' in found and 'private/path' not in found
    prefill=client.get('/devices/1/equipment?source_equipment=1').text
    assert 'name="address" maxlength="255" value="192.0.2.41"' in prefill
    assert 'private/path' not in prefill
    missing=client.get('/devices/connections?q=192.0.2.42&scope=all').text
    assert 'Forbidden host' not in missing and 'Нужно настроить' not in missing


@pytest.mark.parametrize('address,expected', [
    ('192.0.2.179', '192.0.2.179'),
    ('server.local', 'server.local'),
    ('ssh operator@192.0.2.179', '192.0.2.179'),
    ('ssh -p 2222 operator@server.local', 'server.local'),
    ('ssh://operator@192.0.2.179:2222', '192.0.2.179'),
    ('https://server.local/admin', 'server.local'),
    ('rdp://server.local:3390', 'server.local'),
    ('vnc://[2001:db8::1]:5900', '2001:db8::1'),
    ('ssh operator@server.local;whoami', None),
    ('ssh operator@server.local uptime', None),
    ('ssh -o ProxyCommand=anything operator@server.local', None),
    ('ssh -p 99999 operator@server.local', None),
    ('ssh://operator:password@server.local', None),
    ('ssh://operator@server.local:bad', None),
    ('ssh://operator@server.local?command=id', None),
    ('https://operator:password@server.local', None),
    ('javascript:alert(1)', None),
])
def test_reference_address_extracts_only_valid_host(address, expected):
    from templates.devices.devices import safe_source_hostname
    assert safe_source_hostname(address) == expected


def test_vault_accepts_ssh_reference_and_preserves_saved_target(ready):
    app, client = ready
    edit_url = '/passwords/entry/1/edit'
    page = client.get(edit_url)
    assert page.status_code == 200 and 'Адрес / URL' in page.text
    assert 'input type="text" class="form-control" id="url" name="url"' in page.text
    with app.app_context():
        saved_secret = db.session.get(PasswordEntry, 1).password_encrypted
    fields = {'name': 'Synthetic credential', 'username': 'tech',
              'url': 'ssh tech@192.0.2.179', 'password': '',
              'csrf_token': csrf(client, 'browser_csrf_token')}
    assert client.post(edit_url, data=fields).status_code == 302
    assert client.post(edit_url, data={**fields, 'url': 'x' * 501}).status_code == 400
    assert client.post(edit_url, data={**fields, 'url': 'host\x00bad'}).status_code == 400
    with app.app_context():
        entry = db.session.get(PasswordEntry, 1)
        assert entry.url == fields['url'] and entry.password_encrypted == saved_secret
        db.session.get(Device, 1).ip_address = None
        db.session.add(DeviceEquipment(id=1, device_id=1, kind='Router', name='Existing binding', entry_id=1))
        db.session.commit()
    assert 'Existing binding' in client.get('/devices/connections?q=192.0.2.179').text
    page = client.get('/devices/1/equipment?start_protocol=ssh&source_equipment=1').text
    assert 'name="address" maxlength="255" value="192.0.2.179"' in page
    assert re.search(r'<option value="1"\s+selected>Synthetic credential', page)
    assert add(client, name='Saved SSH', address='192.0.2.200').status_code == 302
    # The reference cannot replace a saved target at launch.
    params = decoded(_post_equipment_connect(client, 1, 2))['parameters']
    assert params['hostname'] == '192.0.2.200' and params['username'] == 'tech'
    assert 'ssh tech@' not in str(params)


@pytest.mark.parametrize('address', ['192.0.2.179', 'ssh tech@192.0.2.179', 'https://server.local', ''])
def test_new_vault_entry_reference_field_is_optional(ready, address):
    app, client = ready
    assert client.get('/passwords/entry/add/1').status_code == 200
    response = client.post('/passwords/entry/add/1', data={
        'name': 'New synthetic entry', 'username': 'tech', 'url': address, 'password': 'synthetic-only',
        'csrf_token': csrf(client, 'browser_csrf_token'),
    })
    assert response.status_code == 302
    with app.app_context():
        assert PasswordEntry.query.filter_by(name='New synthetic entry').one().url == address


def test_connection_control_reports_each_blocking_condition(ready):
    from models import PasswordFolder

    app, client = ready
    with app.app_context():
        db.session.add(DeviceEquipment(id=1, device_id=1, kind='SSH', name='Pending profile',
                                       address='192.0.2.179'))
        db.session.commit()
    def blocked(reason):
        html = client.get('/devices/connections').text
        assert 'Подключиться · SSH' in html and reason in html
        assert 'aria-describedby="reason-1"' in html
        assert 'action="/devices/1/equipment/1/connect"' not in html
        assert 'vault-secret' not in html
    blocked('Не выбрана запись из хранилища')
    with app.app_context():
        db.session.get(DeviceEquipment, 1).entry_id = 2
        db.session.commit()
    blocked('Нет доступа к привязанной учётной записи')
    with app.app_context():
        db.session.get(DeviceEquipment, 1).entry_id = 1
        db.session.get(PasswordFolder, 1).organization_id = None
        db.session.commit()
    blocked('Папке с учётной записью не назначена организация')
    with app.app_context():
        db.session.get(PasswordFolder, 1).organization_id = 2
        db.session.commit()
    blocked('Организации устройства и папки паролей не совпадают')
    with app.app_context():
        db.session.get(PasswordFolder, 1).organization_id = 1
        db.session.commit()
    app.config['GUACAMOLE_JSON_SECRET_KEY'] = ''
    blocked('Администратор должен настроить ключ JSON-аутентификации Guacamole')
    app.config['GUACAMOLE_JSON_SECRET_KEY'] = SECRET
    html = client.get('/devices/connections').text
    assert 'Готов к запуску' in html and 'action="/devices/1/equipment/1/connect"' in html
    assert 'aria-describedby="reason-1"' not in html
