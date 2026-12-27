"""Exercise the complete device bulk workflow in real Chromium, disposable PostgreSQL only."""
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
from models import AuditEvent, Device, Organization, Permission, Role, Site, User, UserRole, db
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
    from templates.kkm import kkm_config

    with tempfile.TemporaryDirectory(prefix='device-bulk-browser-') as tmp:
        app.instance_path = tmp
        kkm_config.OBJECTS_FILE = Path(tmp) / 'synthetic-objects.json'
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            org = Organization(name='Synthetic office')
            foreign_org = Organization(name='Other synthetic office')
            db.session.add_all([org, foreign_org])
            db.session.flush()
            allowed = Permission.query.filter(Permission.name.in_(['devices_read', 'devices_manage', 'sites_read', 'sites_manage'])).all()
            role = Role(name='Synthetic device manager', permissions=allowed)
            user = User(username='bulk_manager', organization_id=org.id, first_name='Synthetic manager',
                        password_hash=hash_password('synthetic-browser-pass'), is_active=True)
            db.session.add_all([role, user])
            db.session.flush()
            db.session.add(UserRole(user_id=user.id, role_id=role.id))
            db.session.add_all([Device(name=f'Synthetic terminal {i}', organization_id=org.id, type='ПК',
                                       status='В использовании', location='Office') for i in [1, 2]])
            db.session.add(Device(name='Foreign terminal', organization_id=foreign_org.id, type='ПК',
                                  status='В использовании', location='Office'))
            db.session.add(Site(name='Synthetic site', organization_id=org.id))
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
                context = browser.new_context(viewport={'width': 1280, 'height': 800}, service_workers='block')
                context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(url + '/') else route.abort())
                page = context.new_page()
                page.goto(url + '/users/login')
                page.locator('[name=username]').fill('bulk_manager')
                page.locator('[name=password]').fill('synthetic-browser-pass')
                page.get_by_role('button', name='Войти', exact=True).click()
                page.goto(url + '/devices')
                expect(page.get_by_text('Массовое изменение', exact=True)).to_be_visible()
                expect(page.get_by_text('Foreign terminal', exact=True)).to_have_count(0)
                expect(page.locator('button[name=operation][value=status]')).to_be_disabled()
                page.get_by_role('button', name='Отметить до 50').click()
                expect(page.locator('[data-bulk-count]')).to_have_text('Выбрано: 2 / 50')
                page.get_by_role('button', name='Снять отметки').click()
                expect(page.locator('[data-bulk-count]')).to_have_text('Выбрано: 0 / 50')
                page.get_by_role('button', name='Отметить до 50').click()
                page.locator('select[name=status]').last.select_option('Резерв')
                page.locator('button[name=operation][value=status]').click()
                expect(page.get_by_role('heading', name='Предпросмотр массового изменения')).to_be_visible()
                expect(page.get_by_text('Будет изменено', exact=True)).to_have_count(2)
                with app.app_context():
                    assert Device.query.filter_by(status='Резерв').count() == 0
                page.get_by_role('checkbox', name='Подтверждаю указанные изменения').check()
                page.get_by_role('button', name='Применить изменения').click()
                expect(page.get_by_text('Резерв', exact=True).filter(visible=True)).to_have_count(2)
                with app.app_context():
                    assert Device.query.filter_by(status='Резерв').count() == 2
                    assert Device.query.filter_by(name='Foreign terminal').one().status == 'В использовании'
                    assert AuditEvent.query.filter_by(resource='devices', action='bulk_status').count() == 2
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=10)
            with app.app_context():
                db.session.remove()
                db.drop_all()
    print('Device bulk browser workflow passed')


if __name__ == '__main__':
    main()
