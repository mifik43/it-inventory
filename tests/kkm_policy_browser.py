"""Synthetic browser confirmation of KKM destinations; no equipment connection.

Uses isolated PostgreSQL and denies all transport calls at the Python boundary.
"""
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
        raise RuntimeError('KKM browser regression requires isolated test database.')
    from app import app
    from models import KKMAllowedDestination, db
    from templates.base.database_helper import init_db
    from templates.kkm import kkm_config, kkm_networks
    from templates.roles.database_roles import create_roles_tables

    def no_network(*args, **kwargs):
        raise AssertionError('The destination approval page must never poll equipment')

    kkm_networks.CLIENT.stream = no_network
    with tempfile.TemporaryDirectory(prefix='kkm-policy-browser-') as tmp:
        kkm_config.OBJECTS_FILE = Path(tmp) / 'synthetic-objects.json'
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            create_roles_tables(db.session)
            with kkm_config.edit_objects() as objects:
                for oid, host in (('fixture-private', '192.168.0.9'), ('fixture-public', '8.8.8.8')):
                    objects.append({'id': oid, 'city': 'Тест', 'name': oid, 'host': host, 'port': 50578,
                                    'user': 'synthetic-user', 'password': 'synthetic-secret', 'scheme': 'http'})
        server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
        origin = f'http://127.0.0.1:{server.server_port}'
        app.config['PUBLIC_ORIGIN'] = origin
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                args = {'headless': True, 'args': ['--no-sandbox']}
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                    args['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser = pw.chromium.launch(**args)
                context = browser.new_context(viewport={'width': 1280, 'height': 850}, service_workers='block')
                context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort())
                page = context.new_page()
                page.goto(origin + '/users/login')
                page.locator('[name=username]').fill('admin')
                page.locator('[name=password]').fill(os.environ['INITIAL_ADMIN_PASSWORD'])
                page.get_by_role('button', name='Войти', exact=True).click()
                page.goto(origin + '/kkm/security')
                expect(page.locator('main')).to_contain_text('Без явного правила оборудование не опрашивается')
                expect(page.locator('main')).not_to_contain_text('synthetic-secret')
                expect(page.locator('input[name=object_id]')).to_have_count(2)
                page.get_by_role('button', name='Отметить все предложенные адреса').click()
                expect(page.locator('input[name=object_id]:checked')).to_have_count(2)
                page.get_by_role('button', name='Снять отметки').click()
                expect(page.locator('input[name=object_id]:checked')).to_have_count(0)
                page.get_by_role('button', name='Отметить все предложенные адреса').click()
                form = page.locator('#kkm-approve-form')
                form.locator('[name=confirmed]').check()
                form.locator('[name=confirmed_http]').check()
                form.locator('[name=confirmed_public_http]').check()
                form.get_by_role('button', name='Разрешить выбранные адреса').click()
                expect(page.locator('main')).to_contain_text('Текущие правила (2)')
                expect(page.locator('input[name=object_id]')).to_have_count(0)
                with app.app_context():
                    rules = KKMAllowedDestination.query.all()
                    assert {r.network for r in rules} == {'192.168.0.9/32', '8.8.8.8/32'}
                    assert all(r.legacy_http and not r.auto_repair for r in rules)
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
    print('KKM explicit destination approval browser passed')


if __name__ == '__main__':
    main()
