"""Change asset selection across searches in Chromium; disposable PostgreSQL only."""
import os
import sys
import tempfile
from datetime import timedelta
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
from models import (
    Device,
    Organization,
    Permission,
    Role,
    User,
    UserRole,
    db,
)
from templates.auth.policy import hash_password
from templates.changes.models import Change
from templates.itsm.common import utcnow


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    database = config.SQLALCHEMY_DATABASE_URI
    if (os.getenv('ALLOW_DESTRUCTIVE_TEST_DB') != '1'
            or database.database != os.getenv('TEST_DATABASE_NAME', 'test_db')
            or database.host not in {'localhost', '127.0.0.1', '::1'}):
        raise RuntimeError('Browser regression requires the isolated test database.')
    from app import app
    from templates.base.database_helper import init_db

    password = 'synthetic-change-search-pass'
    with tempfile.TemporaryDirectory(prefix='change-search-browser-') as tmp:
        app.instance_path = tmp
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            org = Organization(name='Change fixture office')
            foreign = Organization(name='Other fixture office')
            db.session.add_all([org, foreign])
            db.session.flush()
            for key, extra in [('manager', ['change_manage', 'devices_read']), ('reader', [])]:
                rights = ['change_read', *extra]
                role = Role(name='Change fixture '+key,
                            permissions=Permission.query.filter(Permission.name.in_(rights)).all())
                user = User(username='change_'+key, organization_id=org.id, is_active=True,
                            password_hash=hash_password(password))
                db.session.add_all([role, user])
                db.session.flush()
                db.session.add(UserRole(user_id=user.id, role_id=role.id))
            first = Device(name='A first fixture router', organization_id=org.id, type='router', location='Office')
            last = Device(name='Z late fixture server', organization_id=org.id, type='server', location='Office')
            db.session.add_all([first, last, Device(name='Z late foreign fixture server', organization_id=foreign.id,
                                                   type='server', location='Other')])
            db.session.add_all([Device(name=f'Middle fixture {i:03d}', organization_id=org.id,
                                       type='router', location='Office') for i in range(300)])
            db.session.flush()
            first_key, last_key = f'device:{first.id}', f'device:{last.id}'
            oid = org.id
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
                    page.locator('[name=username]').fill('change_'+key)
                    page.locator('[name=password]').fill(password)
                    page.get_by_role('button', name='Войти', exact=True).click()
                    return page

                def search(page, q):
                    page.get_by_placeholder('Поиск доступных активов').fill(q)
                    page.get_by_role('button', name='Найти активы').click()

                for width in (1280, 390):
                    page = login('manager', width)
                    page.goto(origin+'/changes/new')
                    expect(page.locator(f'#assets option[value="{last_key}"]')).to_have_count(0)
                    page.locator('[name=title]').fill(f'Fixture maintenance {width}')
                    page.locator('[name=risk]').select_option('high')
                    now = utcnow()
                    for name, value in [('window_start', now+timedelta(days=1)),
                                        ('window_end', now+timedelta(days=1,hours=1))]:
                        page.locator(f'[name={name}]').fill(value.strftime('%Y-%m-%dT%H:%M'))
                    for field in ('risk_reason', 'impact', 'plan', 'rollback_plan', 'checklist'):
                        page.locator(f'[name={field}]').fill('Synthetic '+field)
                    page.locator('#assets').select_option(first_key)
                    search(page, 'Z late')
                    expect(page.locator(f'#assets option[value="{last_key}"]')).to_have_count(1)
                    expect(page.locator('[name=title]')).to_have_value(f'Fixture maintenance {width}', timeout=3000)
                    expect(page.locator('[name=risk]')).to_have_value('high')
                    for field in ('risk_reason', 'impact', 'plan', 'rollback_plan', 'checklist'):
                        expect(page.locator(f'[name={field}]')).to_have_value('Synthetic '+field)
                    assert page.locator('#assets').evaluate('(el) => [...el.selectedOptions].map(o=>o.value)') == [first_key]
                    expect(page.locator('#assets option', has_text='foreign fixture')).to_have_count(0)
                    page.locator('#assets').select_option([first_key, last_key])
                    search(page, 'not a fixture result')
                    expect(page.locator('#assets option')).to_have_count(2)
                    assert set(page.locator('#assets').evaluate('(el) => [...el.selectedOptions].map(o=>o.value)')) == {first_key, last_key}
                    page.route('**/changes/new?q=*', lambda route: route.abort())
                    search(page, 'Middle')
                    expect(page.get_by_role('status').filter(has_text='Не удалось')).to_be_visible()
                    expect(page.locator('[name=title]')).to_have_value(f'Fixture maintenance {width}')
                    assert set(page.locator('#assets').evaluate('(el) => [...el.selectedOptions].map(o=>o.value)')) == {first_key, last_key}
                    page.unroute('**/changes/new?q=*')
                    page.get_by_role('button', name='Сохранить черновик').click()
                    expect(page.get_by_role('heading', name=f'Fixture maintenance {width}')).to_be_visible()
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')
                    with app.app_context():
                        row = Change.query.filter_by(title=f'Fixture maintenance {width}', organization_id=oid).one()
                        assert {f'{a.kind}:{a.resource_id}' for a in row.assets} == {first_key, last_key}
                        assert row.risk == 'high' and row.plan == 'Synthetic plan'
                    # Editing follows the same search path. A concurrent revision must
                    # never replace the active selection or reset the unsaved title.
                    page.get_by_role('link', name='Редактировать', exact=True).click()
                    edit_url = page.url
                    expect(page.locator('#assets option:checked')).to_have_count(2)
                    page.locator('[name=title]').fill(f'Edited maintenance {width}')
                    search(page, 'Middle fixture 299')
                    expect(page.locator('#assets option', has_text='Middle fixture 299')).to_have_count(1)
                    expect(page.locator('[name=title]')).to_have_value(f'Edited maintenance {width}')
                    page.get_by_role('button', name='Сохранить черновик').click()
                    expect(page.get_by_role('heading', name=f'Edited maintenance {width}')).to_be_visible()
                    page.goto(edit_url)
                    page.locator('[name=title]').fill('Local unsaved revision')
                    other = page.context.new_page()
                    other.goto(edit_url)
                    other.locator('[name=title]').fill(f'Concurrent maintenance {width}')
                    other.get_by_role('button', name='Сохранить черновик').click()
                    expect(other.get_by_role('heading', name=f'Concurrent maintenance {width}')).to_be_visible()
                    search(page, 'Middle fixture 298')
                    expect(page.locator('#change-asset-search-status')).to_contain_text('редакция плана изменилась')
                    expect(page.locator('[name=title]')).to_have_value('Local unsaved revision')
                    expect(page.locator('#assets option:checked')).to_have_count(2)
                    with page.expect_response(lambda response, path=edit_url: response.request.method == 'POST'
                                              and response.url == path) as stale:
                        page.get_by_role('button', name='Сохранить черновик').click()
                    assert stale.value.status == 409
                    with app.app_context():
                        row = Change.query.filter_by(title=f'Concurrent maintenance {width}', organization_id=oid).one()
                        assert row.revision == 3 and {f'{a.kind}:{a.resource_id}' for a in row.assets} == {first_key, last_key}
                    page.context.close()
                reader = login('reader', 390)
                assert reader.goto(origin+'/changes/new?q=Z').status == 403
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
        print('Change asset search browser OK: desktop/mobile, retained fields, selections, failure, scoped PostgreSQL draft')


if __name__ == '__main__':
    main()
