"""Exercise the existing device agent onboarding in real Chromium, disposable PostgreSQL only."""
import os
import sys
import tempfile
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ['MONITOR_WATCHDOG'] = 'false'

from config import config
from models import (
    Device,
    DeviceMonitor,
    Organization,
    Permission,
    Role,
    User,
    UserRole,
    db,
)
from templates.auth.policy import hash_password


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    database = config.SQLALCHEMY_DATABASE_URI
    if (os.getenv('ALLOW_DESTRUCTIVE_TEST_DB') != '1' or database.database != os.getenv('TEST_DATABASE_NAME', 'test_db')
            or database.host not in {'localhost', '127.0.0.1', '::1'}):
        raise RuntimeError('Browser regression requires the isolated test database.')
    from app import app
    from templates.base.database_helper import init_db

    password = 'synthetic-agent-browser-pass'
    with tempfile.TemporaryDirectory(prefix='availability-agent-browser-') as tmp:
        app.instance_path = tmp
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            org = Organization(name='Agent fixture office')
            foreign = Organization(name='Foreign fixture office')
            db.session.add_all([org, foreign])
            db.session.flush()
            ids = []
            for name, kind in [('Fixture network KKM', 'ККМ'), ('Fixture PC', 'ПК')]:
                device = Device(name=name, organization_id=org.id, type=kind, location='Office')
                db.session.add(device)
                db.session.flush()
                ids.append(device.id)
            foreign_device = Device(name='Foreign device', organization_id=foreign.id, type='router', location='Other')
            db.session.add(foreign_device)
            for key, extra in [('manager', ['devices_manage', 'monitoring_manage']), ('reader', [])]:
                rights = ['devices_read', 'monitoring_read', *extra]
                role = Role(name='Agent fixture '+key,
                            permissions=Permission.query.filter(Permission.name.in_(rights)).all())
                user = User(username='agent_'+key, organization_id=org.id, is_active=True,
                            password_hash=hash_password(password))
                db.session.add_all([role, user])
                db.session.flush()
                db.session.add(UserRole(user_id=user.id, role_id=role.id))
            foreign_id = foreign_device.id
            db.session.commit()

        # HTTPS only for the browser test. The browser ignores its temporary
        # certificate; no agent signal or TCP connection to any target is sent.
        server = make_server('127.0.0.1', 0, app, threaded=True,
                             request_handler=QuietHandler, ssl_context='adhoc')
        origin = f'https://127.0.0.1:{server.server_port}'
        app.config['PUBLIC_ORIGIN'] = origin
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                args = {'headless': True, 'args': ['--no-sandbox', '--disable-dev-shm-usage']}
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                    args['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser = pw.chromium.launch(**args)

                def login(key, width=1280):
                    context = browser.new_context(viewport={'width': width, 'height': 844},
                                                  ignore_https_errors=True, service_workers='block', accept_downloads=True)
                    context.route('**/*', lambda route: route.continue_()
                                  if route.request.url.startswith(origin + '/') else route.abort())
                    page = context.new_page()
                    page.goto(origin+'/users/login')
                    page.locator('[name=username]').fill('agent_'+key)
                    page.locator('[name=password]').fill(password)
                    page.get_by_role('button', name='Войти', exact=True).click()
                    return page

                prefix = origin+'/monitoring/devices/'
                for did, width in zip(ids, (1280, 390), strict=True):
                    page = login('manager', width)
                    page.goto(prefix+str(did))
                    with page.expect_response(lambda response: response.request.method == 'POST'
                                              and response.url.startswith(prefix)) as enrollment:
                        page.get_by_role('button', name='Включить и получить токен').click()
                    assert enrollment.value.status == 200 and enrollment.value.headers.get('cache-control') == 'no-store'
                    token = page.locator('#monitor-token').inner_text()
                    assert token not in page.url
                    assert len(token) == 43
                    commands = page.locator('pre')
                    expect(commands.filter(has_text=f'--save-token device-{did}.token')).to_be_visible(timeout=5000)
                    assert not any(token in text for text in commands.all_text_contents())
                    expect(page.get_by_text('доверенный HTTPS-адрес', exact=False)).to_be_visible()
                    expect(page.get_by_text(origin, exact=True)).to_be_visible()
                    page.get_by_text('Сетевое устройство', exact=False).filter(has_text='TCP').click()
                    expect(commands.filter(has_text='--tcp-host 192.0.2.179')).to_be_visible()
                    tcp = commands.filter(has_text='--tcp-host').inner_text()
                    assert f'device-{did}.token' in tcp and origin in tcp and '--inventory' not in tcp
                    page.get_by_text('Компьютер с агентом', exact=False).filter(has_text='характеристик').click()
                    expect(commands.filter(has_text='up --inventory')).to_be_visible()
                    assert 'компьютера агента' in page.content()
                    with page.expect_download() as downloaded:
                        page.get_by_role('link', name='Скачать device_signal.py').click()
                    assert downloaded.value.suggested_filename == 'device_signal.py'
                    assert '--save-token' in Path(downloaded.value.path()).read_text()
                    assert token not in Path(downloaded.value.path()).read_text()
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')
                    page.get_by_role('link', name='Вернуться к устройству').click()
                    expect(page.locator('#monitor-token')).to_have_count(0)
                    assert token not in page.content()
                    expect(page.locator('details[aria-label="Настройка агента"]')).not_to_have_attribute('open', '')
                    with app.app_context():
                        monitor = db.session.get(DeviceMonitor, did)
                        assert monitor and monitor.state == 'waiting' and monitor.token_hash != token
                    page.context.close()
                reader = login('reader', 390)
                reader.goto(prefix+str(ids[0]))
                expect(reader.get_by_role('link', name='Скачать device_signal.py')).to_have_count(0)
                assert reader.goto(prefix+'device_signal.py').status == 403
                assert reader.goto(prefix+str(foreign_id)).status == 404
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
        print('Availability agent onboarding browser OK: desktop/mobile, HTTPS origin, one-time token, modes and scope')


if __name__ == '__main__':
    main()
