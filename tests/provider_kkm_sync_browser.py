"""Synthetic PostgreSQL + Chromium provider reconciliation workflow."""
import os
import sys
import tempfile
from pathlib import Path
from threading import Thread

from cryptography.fernet import Fernet
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ['MONITOR_WATCHDOG'] = 'false'
os.environ['PASSWORD_VAULT_KEY'] = Fernet.generate_key().decode()


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    from config import config
    database = config.SQLALCHEMY_DATABASE_URI
    if (os.getenv('ALLOW_DESTRUCTIVE_TEST_DB') != '1' or database.database != os.getenv('TEST_DATABASE_NAME', 'test_db')
            or database.host not in {'localhost', '127.0.0.1', '::1'}):
        raise RuntimeError('Provider browser regression requires the isolated test database.')
    from app import app
    from models import Organization, Provider, db
    from templates.base.database_helper import init_db
    from templates.kkm import kkm_config
    from templates.roles.database_roles import create_roles_tables

    with tempfile.TemporaryDirectory(prefix='provider-sync-browser-') as tmp:
        kkm_config.OBJECTS_FILE = Path(tmp) / 'synthetic-objects.json'
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            create_roles_tables(db.session)
            first = Organization(name='ООО Альфа')
            second = Organization(name='ООО Бета')
            db.session.add_all([first, second])
            db.session.flush()
            provider = Provider(name='Fixture ISP', service_type='Интернет', city='Тула', object_location='Точка А',
                                organization_id=second.id, contract_number='fixture-contract')
            ambiguous = Provider(name='Ambiguous ISP', service_type='Интернет', city='Тула', object_location='Другая точка')
            db.session.add_all([provider, ambiguous])
            db.session.commit()
            provider_id, target_id = provider.id, first.id
            with kkm_config.edit_objects() as objects:
                for oid, name, entity in (('one', 'Точка А', 'ООО Альфа'), ('two', 'Точка Б', 'ООО Бета')):
                    objects.append({'id': oid, 'city': 'Тула', 'name': name, 'legal_entity': entity,
                                    'host': '192.0.2.1', 'port': 50578, 'user': 'fixture', 'password': 'fixture-secret'})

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
                context = browser.new_context(viewport={'width': 1440, 'height': 900}, service_workers='block')
                context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort())
                page = context.new_page()
                page.goto(origin + '/users/login')
                page.locator('[name=username]').fill('admin')
                page.locator('[name=password]').fill(os.environ['INITIAL_ADMIN_PASSWORD'])
                page.get_by_role('button', name='Войти', exact=True).click()
                page.goto(origin + '/providers')
                page.get_by_role('link', name='Сверить организации по ККМ').click()
                expect(page.locator('main')).to_contain_text('Город и объект')
                expect(page.locator('main')).not_to_contain_text('fixture-secret')
                expect(page.locator('main')).not_to_contain_text('192.0.2.1')
                choice = page.get_by_role('checkbox', name=f'Выбрать запись {provider_id}')
                expect(choice).not_to_be_checked()
                expect(page.locator('.provider-org-choice')).to_have_count(1)
                page.get_by_role('button', name='Выбрать все предложения на странице').click()
                expect(choice).to_be_checked()
                page.get_by_role('button', name='Снять отметки').click()
                expect(choice).not_to_be_checked()
                choice.check()
                page.get_by_label('Подтверждаю изменение организаций').check()
                page.get_by_role('button', name='Применить выбранные изменения').click()
                expect(page.locator('main')).to_contain_text('Уже совпадает')
                expect(page.locator('.provider-org-choice')).to_have_count(0)
                with app.app_context():
                    updated = db.session.get(Provider, provider_id)
                    assert updated.organization_id == target_id and updated.contract_number == 'fixture-contract'
                    assert Provider.query.filter_by(name='Ambiguous ISP').one().organization_id is None
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
    print('Provider KKM organization reconciliation browser passed')


if __name__ == '__main__':
    main()
