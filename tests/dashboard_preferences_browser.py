"""Real UI regression for personalized dashboard and bounded scoped search (disposable database only)."""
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
        raise RuntimeError('Browser regression requires the isolated test database.')
    from app import app
    from models import (
        Device,
        Document,
        Organization,
        Permission,
        Role,
        User,
        UserRole,
        db,
    )
    from templates.auth.policy import hash_password
    from templates.base.database_helper import init_db
    from templates.kkm import kkm_config
    from templates.roles.database_roles import create_roles_tables

    with tempfile.TemporaryDirectory(prefix='dashboard-browser-') as tmp:
        app.instance_path = tmp
        kkm_config.OBJECTS_FILE = Path(tmp) / 'no-real-registry.json'
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            create_roles_tables(db.session)
            local = Organization(name='Fixture local organization')
            foreign = Organization(name='Fixture foreign organization')
            role = Role(name='Dashboard browser role', permissions=Permission.query.filter(Permission.name.in_(
                ('devices_read', 'documents_read', 'organizations_read'))).all())
            db.session.add_all([local, foreign, role])
            db.session.flush()
            user = User(username='fixture-dashboard-user', organization_id=local.id,
                        password_hash=hash_password('fixture-dashboard-password'), is_active=True)
            db.session.add(user)
            db.session.flush()
            db.session.add_all([UserRole(user_id=user.id, role_id=role.id),
                                Document(title='Fixture local document', organization_id=local.id, author_id=user.id),
                                Document(title='Fixture foreign document', organization_id=foreign.id, author_id=user.id),
                                Device(name='Fixture foreign device', type='PC', location='Office', organization_id=foreign.id)])
            db.session.add_all(Device(name=f'Fixture Device{i:02}', type='PC', location='Office', organization_id=local.id)
                               for i in range(35))
            db.session.commit()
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

                def login(context):
                    context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin + '/') else route.abort())
                    page = context.new_page()
                    page.goto(origin + '/users/login')
                    page.locator('[name=username]').fill('fixture-dashboard-user')
                    page.locator('[name=password]').fill('fixture-dashboard-password')
                    page.get_by_role('button', name='Войти', exact=True).click()
                    page.wait_for_url(origin + '/')
                    return page

                context = browser.new_context(viewport={'width': 1280, 'height': 850}, service_workers='block')
                page = login(context)
                expect(page.get_by_role('heading', name='Последние устройства')).to_be_visible()
                page.get_by_text('Настроить дашборд', exact=True).click()
                expect(page.locator('#widget-devices')).to_be_checked()
                expect(page.locator('#widget-providers')).to_have_count(0)
                page.locator('#widget-devices').uncheck()
                page.get_by_role('form', name='Настройка дашборда').get_by_role('button', name='Сохранить').click()
                expect(page.get_by_role('heading', name='Последние устройства')).to_have_count(0)
                page.reload()
                expect(page.get_by_role('heading', name='Последние устройства')).to_have_count(0)
                second_context = browser.new_context(viewport={'width': 390, 'height': 844}, service_workers='block')
                second = login(second_context)
                expect(second.get_by_role('heading', name='Последние устройства')).to_have_count(0)
                second.get_by_text('Настроить дашборд', exact=True).click()
                expect(second.locator('#widget-devices')).not_to_be_checked()
                second.get_by_role('button', name='Вернуть исходный вид').click()
                expect(second.get_by_role('heading', name='Последние устройства')).to_be_visible()
                page.reload()
                expect(page.get_by_role('heading', name='Последние устройства')).to_be_visible()

                # The actual top-bar search and category control stay scoped.
                page.locator('#site-search').fill('Fixture')
                page.locator('form').filter(has=page.locator('#site-search')).get_by_role('button').click()
                expect(page.get_by_text('Fixture local document', exact=True)).to_be_visible()
                expect(page.get_by_text('Fixture foreign document', exact=True)).to_have_count(0)
                expect(page.get_by_text('Fixture foreign organization', exact=True)).to_have_count(0)
                expect(page.locator('#global-search-section option[value=providers]')).to_have_count(0)
                form = page.locator('form').filter(has=page.locator('#global-search-section'))
                form.locator('#global-search-section').select_option('documents')
                form.get_by_role('button', name='Найти').click()
                expect(page.get_by_text('Fixture local document', exact=True)).to_be_visible()
                expect(page.get_by_text('Fixture Device00', exact=True)).to_have_count(0)
                form.locator('#global-search-section').select_option('devices')
                form.get_by_role('button', name='Найти').click()
                expect(page.get_by_text('Fixture Device29', exact=True)).to_be_visible()
                expect(page.get_by_text('Fixture Device30', exact=True)).to_have_count(0)
                page.get_by_role('link', name='Далее →').click()
                expect(page.get_by_text('Fixture Device34', exact=True)).to_be_visible()
                expect(page.get_by_text('Fixture Device29', exact=True)).to_have_count(0)
                page.get_by_role('link').filter(has_text='Fixture Device34').click()
                assert '/card' in page.url
                expect(page.locator('body')).to_contain_text('Fixture Device34')
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
    print('PASS: dashboard preference save/reload/reset, mobile and cross-browser persistence, role-aware search categories and direct equipment links.')


if __name__ == '__main__':
    main()
