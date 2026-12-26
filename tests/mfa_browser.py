"""Full application MFA enrollment/login in Chromium, isolated PostgreSQL only."""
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


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    from config import config
    database = config.SQLALCHEMY_DATABASE_URI
    if (os.getenv('ALLOW_DESTRUCTIVE_TEST_DB') != '1' or database.database != os.getenv('TEST_DATABASE_NAME', 'test_db')
            or database.host not in {'localhost', '127.0.0.1', '::1'}):
        raise RuntimeError('MFA browser regression requires the isolated test database.')
    from types import SimpleNamespace

    from cryptography.fernet import Fernet
    # Always synthetic, never use a real vault key during this destructive fixture.
    os.environ['PASSWORD_VAULT_KEY'] = Fernet.generate_key().decode()
    from app import app
    from models import MfaCredential, MfaRecoveryCode, db
    from templates.auth import mfa
    from templates.base.database_helper import init_db
    from templates.kkm import kkm_config
    from templates.roles.database_roles import create_roles_tables
    clock = [1_800_000_000]
    mfa.time = SimpleNamespace(time=lambda: clock[0])

    with tempfile.TemporaryDirectory(prefix='mfa-browser-') as tmp:
        app.instance_path = tmp
        kkm_config.OBJECTS_FILE = Path(tmp) / 'synthetic-objects.json'
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            create_roles_tables(db.session)
        server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
        url = f'http://127.0.0.1:{server.server_port}'
        app.config['PUBLIC_ORIGIN'] = url
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                args = {'headless': True, 'args': ['--no-sandbox']}
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                    args['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser = pw.chromium.launch(**args)
                context = browser.new_context(viewport={'width': 1440, 'height': 900}, service_workers='block')
                context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(url + '/') else route.abort())
                page = context.new_page()
                password = os.environ['INITIAL_ADMIN_PASSWORD']

                def login():
                    page.goto(url + '/users/login')
                    page.locator('[name=username]').fill('admin')
                    page.locator('[name=password]').fill(password)
                    page.get_by_role('button', name='Войти', exact=True).click()

                login()
                page.goto(url + '/users/profile')
                page.locator('a[href="/users/mfa"]').click()
                expect(page.locator('h1')).to_contain_text('Двухфакторная аутентификация')
                page.locator('#setup-password').fill(password)
                page.get_by_role('button', name='Подготовить ключ MFA').click()
                secret = page.locator('#mfa-secret').inner_text()
                expect(page.get_by_alt_text('QR-код настройки TOTP')).to_be_visible()
                page.locator('#confirm-factor').fill(mfa.code_for(secret, clock[0] // 30))
                page.get_by_role('button', name='Включить MFA', exact=True).click()
                expect(page.locator('#mfa-recovery-codes li')).to_have_count(10)
                recovery = page.locator('#mfa-recovery-codes li code').first.inner_text()
                assert page.request.get(url + '/users/profile').status == 401
                page.get_by_role('link', name='Войти заново').click()
                login()
                expect(page.locator('h1')).to_have_text('Подтвердите вход')
                assert page.request.get(url + '/users/profile').status == 401
                clock[0] += 30
                page.locator('#mfa-code').fill(mfa.code_for(secret, clock[0] // 30))
                page.get_by_role('button', name='Подтвердить', exact=True).click()
                page.goto(url + '/users/profile')
                expect(page.locator('a[href="/users/mfa"]')).to_contain_text('MFA: включена')
                page.locator('a[href="/users/mfa"]').click()
                expect(page.locator('main')).to_contain_text('MFA включена')
                page.locator('#disable-password').fill(password)
                page.locator('#disable-factor').fill(recovery)
                page.get_by_role('button', name='Отключить MFA', exact=True).click()
                expect(page.locator('#auth-title')).to_have_text('Вход в систему')
                assert page.request.get(url + '/users/profile').status == 401
                with app.app_context():
                    assert MfaCredential.query.count() == MfaRecoveryCode.query.count() == 0
                context.close()
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
        print('MFA enrollment, login challenge and recovery browser regression passed')


if __name__ == '__main__':
    main()
