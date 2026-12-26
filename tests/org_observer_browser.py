"""Full application observer navigation and document download in Chromium."""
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
        raise RuntimeError('Observer browser regression requires the isolated test database.')
    from app import app
    from models import (
        Device,
        Document,
        DocumentVersion,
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

    with tempfile.TemporaryDirectory(prefix='org-observer-browser-') as tmp:
        app.instance_path = tmp
        kkm_config.OBJECTS_FILE = Path(tmp) / 'synthetic-objects.json'
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            create_roles_tables(db.session)
            own = Organization(name='Observer home company')
            foreign = Organization(name='Observer other company')
            db.session.add_all([own, foreign])
            db.session.flush()
            own_id, foreign_id = own.id, foreign.id
            role = Role(name='Synthetic browser observer', permissions=Permission.query.filter(
                Permission.name.in_(['organizations_observe_all', 'devices_read', 'documents_read'])).all())
            user = User(username='observer_browser', first_name='Observer', organization_id=own_id,
                        password_hash=hash_password('synthetic-observer-pass'), is_active=True)
            db.session.add_all([role, user])
            db.session.flush()
            db.session.add(UserRole(user_id=user.id, role_id=role.id))
            own_device = Device(name='Own observer terminal', type='PC', location='Desk', organization_id=own_id)
            foreign_device = Device(name='Foreign observer terminal', type='PC', location='Desk', organization_id=foreign_id)
            document = Document(title='Observed document', organization_id=foreign_id, author_id=user.id)
            db.session.add_all([own_device, foreign_device, document])
            db.session.flush()
            foreign_device_id, document_id = foreign_device.id, document.id
            files = Path(tmp) / 'documents'
            files.mkdir()
            (files / 'observed.txt').write_text('Synthetic observer file.')
            db.session.add(DocumentVersion(document_id=document_id, filename='observed.txt',
                                           filepath='documents/observed.txt', uploaded_by=user.id))
            db.session.commit()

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
                context = browser.new_context(viewport={'width': 1440, 'height': 900}, service_workers='block',
                                              accept_downloads=True)

                def intercept(route):
                    if route.request.url.startswith(url + '/'):
                        route.continue_()
                    elif route.request.url.endswith('/bootstrap.min.css') and os.getenv('PLAYWRIGHT_BOOTSTRAP_CSS'):
                        route.fulfill(path=os.environ['PLAYWRIGHT_BOOTSTRAP_CSS'], content_type='text/css')
                    elif 'bootstrap-icons@1.8.1/font/' in route.request.url and os.getenv('PLAYWRIGHT_ICON_DIR'):
                        asset = route.request.url.split('?')[0].rsplit('/', 1)[-1]
                        icons = Path(os.environ['PLAYWRIGHT_ICON_DIR'])
                        if asset == 'bootstrap-icons.css':
                            route.fulfill(path=str(icons / asset), content_type='text/css')
                        elif asset in ('bootstrap-icons.woff', 'bootstrap-icons.woff2'):
                            route.fulfill(path=str(icons / 'fonts' / asset),
                                          content_type='font/woff2' if asset.endswith('woff2') else 'font/woff')
                        else:
                            route.abort()
                    else:
                        route.abort()

                context.route('**/*', intercept)
                page = context.new_page()
                page.goto(url + '/users/login')
                page.locator('[name=username]').fill('observer_browser')
                page.locator('[name=password]').fill('synthetic-observer-pass')
                page.get_by_role('button', name='Войти', exact=True).click()
                expect(page.locator('#menu-filter')).to_be_visible()
                page.locator('#menu-filter').fill('Обзор организаций')
                observer_link = page.locator('#menu-tree a[href="/organizations/observe"]')
                expect(observer_link).to_be_visible(timeout=5000)
                observer_link.click()
                page.get_by_role('link', name='Observer other company', exact=False).click()
                expect(page.locator('main')).to_contain_text('Только чтение')
                expect(page.locator('main')).to_contain_text('Foreign observer terminal')
                expect(page.locator('main')).not_to_contain_text('Own observer terminal')
                expect(page.locator('.app-topbar')).to_contain_text('Observer home company')
                page.get_by_role('link', name='Документы', exact=True).click()
                page.get_by_role('link', name='Открыть', exact=True).click()
                expect(page.locator('main')).to_contain_text('Observed document')
                with page.expect_download() as downloaded:
                    page.get_by_role('link', name='Скачать', exact=True).click()
                assert downloaded.value.suggested_filename == 'observed.txt'
                assert Path(downloaded.value.path()).read_text() == 'Synthetic observer file.'
                # No authority to the ordinary device route was gained.
                assert page.request.get(url + f'/devices/{foreign_device_id}/card').status == 404
                page.goto(url + '/devices')
                expect(page.locator('main')).to_contain_text('Own observer terminal')
                expect(page.locator('main')).not_to_contain_text('Foreign observer terminal')
                context.close()
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
        print('Organization observer browser regression passed')


if __name__ == '__main__':
    main()
