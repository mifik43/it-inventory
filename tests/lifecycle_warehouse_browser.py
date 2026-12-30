"""Exercise the existing lifecycle-to-warehouse blocker handoff in real Chromium, disposable PostgreSQL only."""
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
    Organization,
    Permission,
    Role,
    StockMovement,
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
    from templates.employee_lifecycle.models import EmployeeLifecycle

    password = 'synthetic-lifecycle-handoff-pass'
    with tempfile.TemporaryDirectory(prefix='lifecycle-handoff-browser-') as tmp:
        app.instance_path = tmp
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            org = Organization(name='Lifecycle fixture office')
            foreign = Organization(name='Foreign fixture office')
            db.session.add_all([org, foreign])
            db.session.flush()
            rights = ['users_read', 'employee_lifecycle_read', 'warehouse_read', 'devices_read']
            staff = {}
            for key, extra in [('manager', ['users_manage', 'employee_lifecycle_manage', 'employee_lifecycle_approve',
                                             'warehouse_manage', 'devices_manage']), ('reader', [])]:
                role = Role(name='Lifecycle fixture '+key,
                            permissions=Permission.query.filter(Permission.name.in_([*rights, *extra])).all())
                user = User(username='lifecycle_'+key, organization_id=org.id, is_active=True,
                            password_hash=hash_password(password))
                db.session.add_all([role, user])
                db.session.flush()
                db.session.add(UserRole(user_id=user.id, role_id=role.id))
                staff[key] = user.id
            targets = []
            for width in (1280, 390):
                target = User(username=f'legacy_fixture_{width}', organization_id=org.id,
                              is_active=True, password_hash=hash_password(password))
                db.session.add(target)
                db.session.flush()
                asset = Device(name=f'Legacy fixture laptop {width}', organization_id=org.id,
                               type='ПК', location='Office', status='В использовании', assigned_to=target.display_name)
                db.session.add_all([asset,
                    Device(name=f'Foreign fixture laptop {width}', organization_id=foreign.id,
                           type='ПК', location='Other', status='В использовании', assigned_to=target.display_name)])
                db.session.flush()
                targets.append((target.id, asset.id, width))
            manager_id = staff['manager']
            foreign_oid = foreign.id
            db.session.commit()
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

                def login(key, width=1280):
                    context = browser.new_context(viewport={'width': width, 'height': 844}, service_workers='block')
                    context.route('**/*', lambda route: route.continue_()
                                  if route.request.url.startswith(origin + '/') else route.abort())
                    page = context.new_page()
                    page.goto(origin+'/users/login')
                    page.locator('[name=username]').fill('lifecycle_'+key)
                    page.locator('[name=password]').fill(password)
                    page.get_by_role('button', name='Войти', exact=True).click()
                    return page

                reader = login('reader', 390)
                for uid, did, width in targets:
                    page = login('manager', width)
                    page.goto(origin+'/employee-lifecycle/new')
                    page.locator('#kind').select_option('offboarding')
                    page.locator('#employee').select_option(str(uid))
                    page.locator('#owner').select_option(str(manager_id))
                    page.locator('#confirm').check()
                    page.get_by_role('button', name='Создать процесс').click()
                    case_url = page.url
                    expect(page.get_by_role('heading', name='Чек-лист')).to_be_visible()
                    page.locator('#evidence').fill('77')
                    page.locator('#step-confirm').check()
                    with page.expect_response(lambda response, path=case_url:
                                              response.request.method == 'POST' and response.url == path) as blocked:
                        page.get_by_role('button', name='Подтвердить шаг').click()
                    assert blocked.value.status == 409
                    page.goto(case_url)
                    blocker = page.get_by_role('link', name=f'Legacy fixture laptop {width}', exact=False)
                    expect(blocker).to_be_visible(timeout=5000)
                    assert f'Foreign fixture laptop {width}' not in page.content()
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')
                    reader.goto(case_url)
                    expect(reader.get_by_role('link', name=f'Legacy fixture laptop {width}', exact=False)).to_have_count(0)
                    assert f'Foreign fixture laptop {width}' not in reader.content()
                    blocker.click()
                    expect(page.get_by_role('heading', name=f'Legacy fixture laptop {width}')).to_be_visible()
                    page.get_by_role('button', name='Оформить · Постановка на учёт').click()
                    page.get_by_role('button', name='Оформить · Возврат на склад').click()
                    page.goto(case_url)
                    expect(blocker).to_have_count(0)
                    expect(page.get_by_text('По текущим данным исходной организации препятствий нет', exact=False)).to_be_visible()
                    page.locator('#evidence').fill('77')
                    page.locator('#step-confirm').check()
                    page.get_by_role('button', name='Подтвердить шаг').click()
                    expect(page.get_by_text('Подтверждено', exact=True)).to_be_visible()
                    with app.app_context():
                        asset = db.session.get(Device, did)
                        row = EmployeeLifecycle.query.filter_by(employee_id=uid).one()
                        assert asset.status == 'На складе' and asset.assigned_to is None
                        assert [m.action for m in StockMovement.query.filter_by(device_id=did).order_by(StockMovement.id)] == ['register', 'return']
                        assert row.steps[0].state == 'confirmed' and row.version == 2
                        assert Device.query.filter_by(organization_id=foreign_oid).count() == 2
                    page.context.close()
                reader.context.close()
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
        print('Lifecycle warehouse blocker browser OK: desktop/mobile, blocked legacy asset, scoped card, manual return, confirmation')


if __name__ == '__main__':
    main()
