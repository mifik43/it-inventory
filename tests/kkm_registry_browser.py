"""Synthetic full-browser KKM recovery: real upload and registry, no device traffic."""
import json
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
    from models import db
    from templates.base.database_helper import init_db
    from templates.kkm import kkm_config, kkm_networks
    from templates.roles.database_roles import create_roles_tables

    alpine = Path(os.environ['KKM_TEST_ALPINE_JS']).resolve(strict=True)
    calls = []

    def no_network(*args, **kwargs):
        calls.append(True)
        raise AssertionError('No equipment requests in registry recovery test')

    kkm_networks.CLIENT.stream = no_network
    with tempfile.TemporaryDirectory(prefix='kkm-registry-browser-') as tmp:
        kkm_config.OBJECTS_FILE = Path(tmp) / 'missing-legacy.json'
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            create_roles_tables(db.session)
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

                def route_local(route):
                    url = route.request.url
                    if url.startswith(origin + '/'):
                        route.continue_()
                    elif url.startswith('https://cdn.jsdelivr.net/npm/alpinejs@'):
                        route.fulfill(path=alpine, content_type='application/javascript')
                    else:
                        route.abort()

                context.route('**/*', route_local)
                page = context.new_page()
                dialogs = []

                def accept(dialog):
                    dialogs.append(dialog.message)
                    dialog.accept()

                page.on('dialog', accept)
                page.goto(origin + '/users/login')
                page.locator('[name=username]').fill('admin')
                page.locator('[name=password]').fill(os.environ['INITIAL_ADMIN_PASSWORD'])
                page.get_by_role('button', name='Войти', exact=True).click()
                for path in ('/kkm/', '/kkm/cards'):
                    page.goto(origin + path)
                    expect(page.get_by_text('Пока нет объектов ККМ', exact=True)).to_be_visible()
                    expect(page.locator('body')).not_to_contain_text('Реестр ККМ ещё не перенесён')
                page.goto(origin + '/kkm/')
                expect(page.get_by_text('Пока нет объектов ККМ', exact=True)).to_be_visible()
                records = [{'id': f'example-{i}', 'city': 'Test city', 'name': f'Synthetic KKM {i}',
                                'host': f'192.168.10.{i}', 'port': 50578, 'user': 'Admin', 'password': 'synthetic-secret',
                                'legal_entity': 'Test company', 'address': 'Test address'}
                           for i in range(1, 45)]
                page.get_by_label('Восстановить из JSON', exact=True).set_input_files({
                    'name': 'objects.json', 'mimeType': 'application/json',
                    'buffer': json.dumps(records).encode(),
                })
                expect(page.locator('span[x-text="obj.name"]').filter(has_text='Synthetic KKM 44')).to_be_visible()
                expect(page.get_by_text('Пока нет объектов ККМ', exact=True)).not_to_be_visible()
                assert any('Сохранено объектов: 44' in entry for entry in dialogs)
                assert 'synthetic-secret' not in page.content()
                page.reload()
                expect(page.locator('span[x-text="obj.name"]')).to_have_count(44)
                page.goto(origin + '/kkm/cards')
                expect(page.locator('span[x-text="obj.name"]')).to_have_count(44)
                page.locator('input[x-model="searchQuery"]').fill('Not a matching object')
                expect(page.get_by_text('Объекты не найдены', exact=True)).to_be_visible()
                with app.app_context():
                    assert kkm_config.registry_status() == {'state': 'ready', 'count': 44}
                    assert kkm_config.get_object_by_id('example-44')['password'] == 'synthetic-secret'
                    assert not kkm_config.OBJECTS_FILE.exists()
                assert not calls
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
    print('KKM 44-object browser recovery passed')


if __name__ == '__main__':
    main()
