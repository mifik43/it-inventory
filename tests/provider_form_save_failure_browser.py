"""Exercise provider encryption failure and retry in real desktop/mobile browser."""
import importlib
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
from models import Organization, Permission, Provider, Role, User, UserRole, db
from templates.auth.policy import hash_password
from templates.password_manager.crypto import decrypt_password, encrypt_password

routes = importlib.import_module('templates.providers.providers')


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def fail_encryption(_password):
    raise ValueError('SYNTHETIC-ENCRYPTION-DETAILS')


def main():
    database = config.SQLALCHEMY_DATABASE_URI
    if (os.getenv('ALLOW_DESTRUCTIVE_TEST_DB') != '1'
            or database.database != os.getenv('TEST_DATABASE_NAME', 'test_db')
            or database.host not in {'localhost', '127.0.0.1', '::1'}):
        raise RuntimeError('Browser regression requires the isolated test database.')
    from app import app
    from templates.base.database_helper import init_db

    with tempfile.TemporaryDirectory(prefix='provider-save-browser-') as tmp:
        app.instance_path = tmp
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            local, foreign = Organization(name='Provider browser office'), Organization(name='Foreign provider office')
            db.session.add_all([local, foreign])
            db.session.flush()
            role = Role(name='Browser provider editor', permissions=Permission.query.filter(
                Permission.name.in_(['providers_read', 'providers_manage'])).all())
            editor = User(username='provider_browser_editor', organization_id=local.id,
                          password_hash=hash_password('synthetic-provider-pass'), is_active=True)
            own = Provider(name='Own provider', service_type='Интернет', object_location='Local office',
                           city='Москва', organization_id=local.id,
                           lk_password_encrypted=encrypt_password('SYNTHETIC-OLD-PASSWORD'))
            other = Provider(name='Foreign private provider', service_type='Интернет', object_location='Foreign office',
                             city='Москва', organization_id=foreign.id)
            db.session.add_all([role, editor, own, other])
            db.session.flush()
            db.session.add(UserRole(user_id=editor.id, role_id=role.id))
            db.session.commit()
            own_id, other_id, local_id = own.id, other.id, local.id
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
                page.locator('[name=username]').fill('provider_browser_editor')
                page.locator('[name=password]').fill('synthetic-provider-pass')
                page.get_by_role('button', name='Войти', exact=True).click()
                for path, action, desired in (
                        ('/add_provider', 'Добавить провайдера', 'New draft provider'),
                        (f'/edit_provider/{own_id}', 'Сохранить изменения', 'Edit draft provider')):
                    if path.startswith('/edit'):
                        page.set_viewport_size({'width': 390, 'height': 844})
                    page.goto(origin + path)
                    form = page.locator('form').filter(has=page.locator('input[name=lk_password]'))
                    expect(form).to_have_count(1)
                    for field, value in {'name': desired, 'object_location': 'Draft office', 'city': 'Казань',
                                         'price': '0', 'contract_date': '2026-03-01',
                                         'lk_login': 'synthetic-login', 'lk_password': 'SYNTHETIC-NEW-PASSWORD'}.items():
                        form.locator(f'input[name={field}]').fill(value)
                    form.locator('select[name=service_type]').select_option('Телефония')
                    form.locator('select[name=status]').select_option('Приостановлен')
                    form.locator('textarea[name=notes]').fill('Draft <notes>')
                    routes.encrypt_password = fail_encryption
                    try:
                        with page.expect_navigation() as failure:
                            form.get_by_role('button', name=action, exact=True).click()
                        assert failure.value.status == 503
                    finally:
                        routes.encrypt_password = encrypt_password
                    expect(page.get_by_role('alert').filter(has_text='Не удалось сохранить провайдера')).to_be_visible()
                    expect(form.locator('input[name=name]')).to_have_value(desired)
                    expect(form.locator('input[name=price]')).to_have_value('0')
                    expect(form.locator('select[name=service_type]')).to_have_value('Телефония')
                    expect(form.locator('select[name=status]')).to_have_value('Приостановлен')
                    expect(form.locator('textarea[name=notes]')).to_have_value('Draft <notes>')
                    expect(form.locator('input[name=lk_password]')).to_have_value('')
                    assert 'SYNTHETIC-ENCRYPTION-DETAILS' not in page.content()
                    assert 'SYNTHETIC-NEW-PASSWORD' not in page.content()
                    assert 'SYNTHETIC-OLD-PASSWORD' not in page.content()
                    assert 'Foreign private provider' not in page.content()
                    form.locator('input[name=lk_password]').fill('SYNTHETIC-NEW-PASSWORD')
                    form.get_by_role('button', name=action, exact=True).click()
                    expect(page.locator('td').filter(has_text=desired).first).to_be_visible()
                assert page.goto(origin + f'/edit_provider/{other_id}').status == 404
                assert page.request.post(origin + '/add_provider', form={'name': 'csrf test'}).status == 403
                with app.app_context():
                    assert Provider.query.count() == 3
                    assert db.session.get(Provider, other_id).name == 'Foreign private provider'
                    for saved in Provider.query.filter_by(organization_id=local_id).all():
                        assert saved.price == 0
                        assert decrypt_password(saved.lk_password_encrypted) == 'SYNTHETIC-NEW-PASSWORD'
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=10)
            with app.app_context():
                db.session.remove()
                db.drop_all()
    print('Provider save failure desktop/mobile browser workflow passed')


if __name__ == '__main__':
    main()
