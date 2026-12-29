"""Real inventory form duplicate-serial recovery against disposable PostgreSQL."""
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
os.environ['RECURRING_TASKS_BACKGROUND'] = 'false'

from config import config
from models import Device, Organization, Permission, Role, User, UserRole, db
from templates.auth.policy import hash_password


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def inventory_form(page):
    form = page.locator('form').filter(has=page.locator('input[name="serial_number"]'))
    expect(form).to_have_count(1)
    return form


def main():
    database = config.SQLALCHEMY_DATABASE_URI
    if (os.getenv('ALLOW_DESTRUCTIVE_TEST_DB') != '1'
            or database.database != os.getenv('TEST_DATABASE_NAME', 'test_db')
            or database.host not in {'localhost', '127.0.0.1', '::1'}):
        raise RuntimeError('Browser regression requires the isolated test database.')
    from app import app
    from templates.base.database_helper import init_db

    with tempfile.TemporaryDirectory(prefix='device-form-browser-') as tmp:
        app.instance_path = tmp
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            local, foreign = Organization(name='Inventory browser office'), Organization(name='Other secret office')
            db.session.add_all([local, foreign])
            db.session.flush()
            role = Role(name='Browser device editor',
                        permissions=Permission.query.filter(Permission.name.in_(
                            ['devices_read', 'devices_manage'])).all())
            editor = User(username='device_browser_editor', organization_id=local.id,
                          password_hash=hash_password('synthetic-device-recovery-pass'), is_active=True)
            existing = Device(name='Existing local device', type='ПК', location='Local desk', status='В использовании',
                              serial_number='OWN-ORIGINAL', organization_id=local.id)
            foreign_device = Device(name='Foreign confidential device', type='ПК', location='Foreign desk',
                                    status='В использовании', serial_number='SYNTHETIC-CONFLICT',
                                    organization_id=foreign.id)
            db.session.add_all([role, editor, existing, foreign_device])
            db.session.flush()
            db.session.add(UserRole(user_id=editor.id, role_id=role.id))
            db.session.commit()
            device_id, foreign_id, org_id = existing.id, foreign_device.id, local.id
        server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
        origin = f'http://127.0.0.1:{server.server_port}'
        app.config['PUBLIC_ORIGIN'] = origin
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                args = {'headless': True, 'args': ['--no-sandbox', '--disable-dev-shm-usage']}
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                    args['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser = pw.chromium.launch(**args)
                context = browser.new_context(viewport={'width': 1280, 'height': 800}, service_workers='block')
                context.route('**/*', lambda route: route.continue_()
                              if route.request.url.startswith(origin + '/') else route.abort())
                page = context.new_page()
                page.goto(origin + '/users/login')
                page.locator('[name=username]').fill('device_browser_editor')
                page.locator('[name=password]').fill('synthetic-device-recovery-pass')
                page.get_by_role('button', name='Войти', exact=True).click()
                for path, action, desired, serial in (
                        ('/add_device', 'Добавить устройство', 'New draft device', 'NEW-UNIQUE'),
                        (f'/edit_device/{device_id}', 'Сохранить изменения', 'Edit draft device', 'OWN-UNIQUE')):
                    if path.startswith('/edit'):
                        page.set_viewport_size({'width': 390, 'height': 844})
                    page.goto(origin + path)
                    form = inventory_form(page)
                    form.locator('input[name=name]').fill(desired)
                    form.locator('input[name=model]').fill('Browser model')
                    form.locator('select[name=type]').select_option('ПК')
                    form.locator('input[name=location]').fill('Browser desk')
                    form.locator('select[name=status]').select_option('Резерв')
                    form.locator('select[name=organization_id]').select_option(str(org_id))
                    form.locator('input[name=serial_number]').fill('SYNTHETIC-CONFLICT')
                    form.locator('textarea[name=specifications]').fill('Keep synthetic draft specifications')
                    with page.expect_navigation() as conflict:
                        form.get_by_role('button', name=action, exact=True).click()
                    assert conflict.value.status == 409
                    expect(page.get_by_role('alert').filter(has_text='Не удалось сохранить устройство')).to_be_visible()
                    expect(form.locator('input[name=name]')).to_have_value(desired)
                    expect(form.locator('input[name=serial_number]')).to_have_value('SYNTHETIC-CONFLICT')
                    expect(form.locator('select[name=status]')).to_have_value('Резерв')
                    expect(form.locator('select[name=organization_id]')).to_have_value(str(org_id))
                    expect(form.locator('textarea[name=specifications]')).to_have_value('Keep synthetic draft specifications')
                    assert '[SQL:' not in page.content() and 'Foreign confidential device' not in page.content()
                    form.locator('input[name=serial_number]').fill(serial)
                    form.get_by_role('button', name=action, exact=True).click()
                    expect(page.get_by_role('link', name=desired, exact=True)).to_be_visible()
                assert page.goto(origin + f'/edit_device/{foreign_id}').status == 404
                with app.app_context():
                    assert Device.query.count() == 3
                    assert db.session.get(Device, device_id).serial_number == 'OWN-UNIQUE'
                    assert db.session.get(Device, foreign_id).name == 'Foreign confidential device'
                    assert Device.query.filter_by(serial_number='NEW-UNIQUE', organization_id=org_id).count() == 1
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=10)
            with app.app_context():
                db.session.remove()
                db.drop_all()
    print('Device form conflict recovery desktop/mobile browser workflow passed')


if __name__ == '__main__':
    main()
