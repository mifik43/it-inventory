"""Real HTTPS browser workflow; the Guacamole destination is a separate synthetic local HTTPS server.

No actual SSH/RDP/VNC host is contacted and all credentials are generated fixtures.
"""
import os
import subprocess
import sys
import tempfile
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from playwright.sync_api import expect, sync_playwright
from pytest import MonkeyPatch
from flask import Flask, request
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ.setdefault('SECRET_KEY','remote-browser-synthetic-only')
os.environ.setdefault('INITIAL_ADMIN_PASSWORD','synthetic-test-password')
from models import Device, DeviceEquipment, PasswordEntry, RemoteAccessEvent, VaultReadEvent, db
from templates.auth.session_security import enforce_browser_security
from tests.test_password_equipment import vault, _decode_guac_payload, _parse_direct_guac_url


class QuietHandler(WSGIRequestHandler):
    def log_request(self,*args,**kwargs):
        pass


def main():
    key = '0123456789abcdef0123456789abcdef'
    with tempfile.TemporaryDirectory(prefix='it-remote-browser-') as tmp, MonkeyPatch.context() as mp:
        app, client = vault.__wrapped__(mp)
        app.config.update(GUACAMOLE_JSON_SECRET_KEY=key,SESSION_COOKIE_SECURE=True,
                          REMOTE_DIAGNOSTIC_NETWORKS='192.0.2.0/24')
        # Never connect to a real remote device from this browser test.
        checked = []
        def mock_probe(host, port, organization_id=None):
            checked.append((host, port))
            return 'tcp_open', 7
        mp.setattr('templates.devices.devices.probe_tcp', mock_probe)
        app.before_request(enforce_browser_security)
        with app.app_context():
            db.session.get(Device,1).ip_address='192.0.2.179'
            db.session.add(DeviceEquipment(id=1,device_id=1,kind='Router',name='Fixture link',
                                           address='192.0.2.179',entry_id=1))
            db.session.commit()
        cert, private = Path(tmp)/'cert.pem',Path(tmp)/'tls-key.pem'
        subprocess.run(['openssl','req','-x509','-newkey','rsa:2048','-sha256','-nodes','-days','1',
                        '-subj','/CN=localhost','-keyout',str(private),'-out',str(cert)],
                       check=True,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)
        received = []
        mock_gateway = Flask('mock-guacamole')
        @mock_gateway.get('/guacamole/')
        def receive():
            # The signed data is exclusively in the fragment, never the GET.
            assert not request.args
            received.append('get')
            return '<html><h1>Mock Guacamole</h1></html>'
        mock_server=make_server('127.0.0.1',0,mock_gateway,threaded=True,ssl_context=(str(cert),str(private)),
                                request_handler=QuietHandler)
        gateway=f'https://127.0.0.1:{mock_server.server_port}/guacamole/'
        app.config['GUACAMOLE_PUBLIC_URL']=gateway
        server=make_server('127.0.0.1',0,app,threaded=True,ssl_context=(str(cert),str(private)),
                           request_handler=QuietHandler)
        base=f'https://127.0.0.1:{server.server_port}';app.config['PUBLIC_ORIGIN']=base
        thread=Thread(target=server.serve_forever,daemon=True);thread.start()
        mock_thread=Thread(target=mock_server.serve_forever,daemon=True);mock_thread.start()
        try:
            with sync_playwright() as pw:
                args={'headless':True,'args':['--no-sandbox']}
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                    args['executable_path']=os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser=pw.chromium.launch(**args)
                context=browser.new_context(ignore_https_errors=True,service_workers='block',viewport={'width':1360,'height':900})
                context.add_cookies([{'name':'session','value':client.get_cookie('session').value,'url':base,
                                      'secure':True,'httpOnly':True,'sameSite':'Lax'}])
                errors=[]; events=[]
                def safe_url(url):
                    u=urlsplit(url);return (u.scheme,u.netloc,u.path)
                context.on('response',lambda r:events.append(('response',r.status,safe_url(r.url))))
                context.on('requestfailed',lambda r:events.append(('failed',r.failure,safe_url(r.url))))
                def route_request(route):
                    url=route.request.url
                    if url.startswith(base+'/') or url.startswith(gateway):
                        route.continue_()
                    else:
                        route.abort()
                context.route('**/*',route_request)
                page=context.new_page();page.on('pageerror',lambda e:errors.append(str(e)))
                page.goto(base+'/passwords/entry/1/edit')
                page.locator('#url').fill('ssh tech@192.0.2.179')
                assert page.locator('#url').evaluate('(input) => input.checkValidity()')
                page.get_by_role('button',name='Сохранить',exact=True).click()
                with app.app_context():
                    assert db.session.get(PasswordEntry,1).url == 'ssh tech@192.0.2.179'
                page.goto(base+'/devices/connections?q=192.0.2.179')
                expect(page.locator('#unconfigured-devices')).to_contain_text('192.0.2.179')
                expect(page.locator('#unconfigured-devices')).to_contain_text('Fixture link')
                expect(page.locator('form[action$="/connect"]')).to_have_count(0)
                page.get_by_role('link',name='Настроить на основе оборудования').click()
                form=page.locator('#remote-create')
                expect(form.locator('[name=address]')).to_have_value('192.0.2.179')
                expect(form.locator('[name=entry_id]')).to_have_value('1')
                expect(form.locator('[name=kind]')).to_have_value('SSH')
                form.locator('[name=kind]').select_option('RDP')
                expect(form.locator('[data-remote-protocols="ssh"]')).to_be_hidden()
                form.locator('details').last.locator('summary').click()
                form.locator('[name=opt_rdp_security]').select_option('nla')
                form.locator('[name=opt_rdp_resize]').select_option('display-update')
                form.get_by_role('button',name='Сохранить подключение').click()
                page.goto(base+'/devices/connections?q=192.0.2.179')
                expect(page.locator('form[action$="/connect"]')).to_have_count(1)
                page.get_by_role('button', name='Проверить TCP').click()
                expect(page.get_by_text('TCP-порт доступен', exact=True)).to_be_visible()
                assert checked == [('192.0.2.179', 3389)]
                page.goto(base+'/devices/connections?q=192.0.2.179')
                page.get_by_role('link', name='Журнал подключений').click()
                expect(page.get_by_text('TCP-порт доступен', exact=True)).to_be_visible()
                assert 'vault-secret' not in page.locator('body').inner_text()
                page.goto(base+'/devices/connections?q=192.0.2.179')

                def launch(protocol):
                    with page.expect_popup() as popup_info:
                        page.locator('form[action$="/connect"] button').click()
                    popup=popup_info.value
                    try:
                        expect(popup.get_by_text('Mock Guacamole')).to_be_visible()
                    except Exception:
                        print('Launch stopped at', safe_url(popup.url), 'body:', popup.locator('body').inner_text()[:250], 'events:', events[-12:], 'mock requests:', len(received))
                        raise
                    url=popup.url
                    name, data = _parse_direct_guac_url(url)
                    assert received[-1] == 'get'
                    assert 'vault-secret' not in url and 'PRIVATE KEY' not in url
                    config = _decode_guac_payload(data,key)
                    assert list(config['connections']) == [name]
                    entry = config['connections'][name]
                    assert entry['protocol']==protocol
                    popup.close()
                    return entry['parameters']

                page.goto(base+'/devices/1/card')
                expect(page.get_by_text('TCP-порт доступен', exact=True)).to_be_visible()
                expect(page.get_by_role('heading', name='Паспорт устройства')).to_be_visible()
                assert 'vault-secret' not in page.locator('body').inner_text()
                rdp=launch('rdp')
                assert rdp['security']=='nla' and rdp['resize-method']=='display-update'
                page.goto(base+'/devices/connections?q=192.0.2.179')
                page.get_by_role('link',name='Редактировать',exact=True).click()
                form=page.locator('[data-remote-profile]')
                form.locator('[name=kind]').select_option('VNC')
                form.locator('[name=opt_vnc_mode]').select_option('view')
                form.locator('[name=opt_vnc_cursor]').select_option('remote')
                expect(form.locator('[data-remote-protocols="rdp"]')).to_be_hidden()
                form.get_by_role('button',name='Сохранить изменения').click()
                page.goto(base+'/devices/connections?q=192.0.2.179')
                vnc=launch('vnc')
                assert vnc['read-only']=='true' and vnc['disable-paste']=='true'
                assert 'security' not in vnc
                # Save a synthetic SSH private key through the real vault form.
                ssh_key=Ed25519PrivateKey.generate().private_bytes(Encoding.PEM,PrivateFormat.OpenSSH,NoEncryption())
                page.goto(base+'/passwords/entry/add/1')
                page.locator('[name=name]').fill('Synthetic key')
                page.locator('[name=username]').fill('operator')
                page.get_by_text('Вместо пароля сохранить приватный SSH-ключ',exact=True).click()
                page.locator('[name=ssh_private_key]').set_input_files({'name':'id_fixture','mimeType':'text/plain','buffer':ssh_key})
                page.get_by_role('button',name='Сохранить',exact=True).click()
                with app.app_context():
                    entry_id=PasswordEntry.query.filter_by(name='Synthetic key').one().id
                page.goto(base+'/devices/connections?q=192.0.2.179')
                page.get_by_role('link',name='Редактировать',exact=True).click()
                form=page.locator('[data-remote-profile]')
                form.locator('[name=kind]').select_option('SSH')
                form.locator('[name=entry_id]').select_option(str(entry_id))
                form.locator('[name=opt_ssh_auth]').select_option('key')
                form.locator('[name=opt_ssh_keepalive]').fill('20')
                form.get_by_role('button',name='Сохранить изменения').click()
                page.goto(base+'/devices/connections?q=192.0.2.179')
                page.set_viewport_size({'width':390,'height':844})
                expect(page.get_by_text('SSH-ключ',exact=True)).to_be_visible()
                ssh=launch('ssh')
                assert ssh['private-key']==ssh_key.decode() and ssh['server-alive-interval']=='20'
                assert 'password' not in ssh
                page.goto(base+'/devices/connections/history?kind=launch')
                expect(page.get_by_text('Ссылка Guacamole выдана', exact=True)).to_have_count(3)
                assert 'vault-secret' not in page.locator('body').inner_text()
                with app.app_context():
                    assert DeviceEquipment.query.count()==2 and VaultReadEvent.query.count()==3
                    assert RemoteAccessEvent.query.filter_by(kind='diagnostic').count()==1
                    assert RemoteAccessEvent.query.filter_by(kind='launch').count()==3
                # Exercise the actual allowlist UI as a global security administrator.
                assert page.goto(base+'/devices/connections/networks').status == 403
                from models import RemoteAllowedNetwork, RemoteNetworkChange, UserRole
                from templates.roles.database_roles import save_role
                from templates.roles.permissions import Permissions, Role
                with app.app_context():
                    role = Role(None, 'Fixture network control', permissions={
                        Permissions.roles_manage, Permissions.organizations_manage_all, Permissions.remote_networks_manage,
                    })
                    save_role(role, db=db.session)
                    db.session.add(UserRole(user_id=1, role_id=role.id))
                    db.session.commit()
                page.set_viewport_size({'width':1360,'height':900})
                page.goto(base+'/devices/connections')
                page.get_by_role('link', name='Разрешённые подсети', exact=True).click()
                expect(page.get_by_role('heading', name='Разрешённые подсети', exact=True)).to_be_visible()
                page.locator('#cidr').fill('198.51.100.0/24')
                page.locator('#label').fill('Fixture VPN')
                page.get_by_role('button', name='Добавить', exact=True).click()
                expect(page.locator('input[name="cidr"][value="198.51.100.0/24"]')).to_be_visible()
                inherited = page.locator('form').filter(has=page.locator('input[name="cidr"][value="192.0.2.0/24"]'))
                inherited.locator('select[name="is_active"]').select_option('0')
                inherited.get_by_role('button', name='Сохранить', exact=True).click()
                expect(page.get_by_text('Отключение', exact=True)).to_be_visible()
                with app.app_context():
                    assert RemoteAllowedNetwork.query.filter_by(organization_id=1, cidr='192.0.2.0/24').one().is_active is False
                    assert RemoteNetworkChange.query.filter_by(organization_id=1).count() == 3
                page.goto(base+'/devices/connections?q=192.0.2.179')
                expect(page.locator('form[action$="/connect"]')).to_have_count(0)
                expect(page.locator('[id^="reason-"]').filter(has_text='IP не входит в разрешённые подсети организации.')).to_have_count(1)
                assert not errors,errors
                browser.close()
                print('PASS: IP discovery, RDP/VNC/SSH HTTPS launch, vault key import, mobile and organization allowlist management.')
        finally:
            server.shutdown();thread.join(timeout=3)
            mock_server.shutdown();mock_thread.join(timeout=3)


if __name__=='__main__':
    main()
