"""Full application navigation/theme regression in Chromium, isolated PostgreSQL only."""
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

from config import config
from models import (
    Device,
    DeviceEquipment,
    DeviceMonitor,
    DeviceOutage,
    ModuleSettings,
    Organization,
    Permission,
    Role,
    User,
    UserRole,
    db,
)
from templates.auth.policy import hash_password
from templates.changes.models import Change, ChangeAsset, ChangeDeferral
from templates.itsm.common import utcnow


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
    from templates.roles.database_roles import create_roles_tables

    with tempfile.TemporaryDirectory(prefix='workspace-browser-') as tmp:
        app.instance_path = tmp
        kkm_config.OBJECTS_FILE = Path(tmp) / 'synthetic-objects.json'
        with app.app_context():
            # Disposable CI database only.
            db.drop_all()
            db.create_all()
            init_db(app)
            create_roles_tables(db.session)
            org = Organization(name='Test office')
            db.session.add(org)
            db.session.flush()
            device = Device(name='Synthetic terminal', type='PC', location='Test room',
                            ip_address='192.0.2.10', organization_id=org.id)
            db.session.add(device)
            db.session.flush()
            oid, terminal_id = org.id, device.id
            db.session.add(DeviceEquipment(device_id=device.id, kind='ssh', name='Test profile', address='192.0.2.10'))
            db.session.add(Device(name='Unconfigured synthetic terminal', type='PC', location='Test room',
                                  ip_address='192.0.2.11', organization_id=org.id))
            limited_role = Role(name='Browser analyst', permissions=Permission.query.filter_by(name='social_analytics').all())
            db.session.add(limited_role)
            applicant_role = Role.query.filter_by(name='Заявитель HelpDesk').one()
            db.session.flush()
            for username, role in (('browser_analyst', limited_role), ('browser_applicant', applicant_role)):
                user = User(username=username, first_name=username, organization_id=org.id,
                            password_hash=hash_password('synthetic-browser-pass'), is_active=True)
                db.session.add(user)
                db.session.flush()
                db.session.add(UserRole(user_id=user.id, role_id=role.id))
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

                context = browser.new_context(viewport={'width': 1440, 'height': 900}, color_scheme='light',
                                              service_workers='block')
                context.route('**/*', intercept)
                page = context.new_page()

                def login(username, password):
                    page.goto(url + '/users/login')
                    page.locator('[name=username]').fill(username)
                    page.locator('[name=password]').fill(password)
                    page.get_by_role('button', name='Войти', exact=True).click()

                login('admin', os.environ['INITIAL_ADMIN_PASSWORD'])
                # Actual create/edit form exposes the complete catalogue and persists granular grants.
                from templates.roles.permissions import Permissions
                page.goto(url + '/create_role')
                from templates.roles.catalog import GROUPS, LEGACY
                expect(page.locator('fieldset')).to_have_count(len(GROUPS))
                itsm = page.locator('fieldset').filter(has_text='ITSM · Управление сервисами')
                expect(itsm).to_have_count(1)
                for name in ('change_read', 'cmdb_read', 'recurring_tasks_read', 'employee_lifecycle_read',
                             'itsm_knowledge_read', 'itsm_report_read', 'itsm_problem_read', 'itsm_problem_manage', 'itsm_problem_verify'):
                    expect(itsm.locator('#' + name)).to_be_enabled()
                expect(page.locator('fieldset input[type=checkbox]')).to_have_count(len(Permissions) - len(LEGACY))
                expect(page.locator('#chat')).to_have_count(0)
                expect(page.locator('#chat_access')).to_be_enabled()
                expect(page.locator('#system_settings_manage')).to_be_enabled()
                page.locator('#name').fill('Browser granular profile')
                for name in ('devices_read', 'ipam_read', 'remote_connect', 'chat_access', 'system_settings_manage', 'cmdb_read', 'itsm_report_read'):
                    page.locator('#' + name).check()
                page.get_by_role('button', name='Создать роль', exact=True).click()
                page.get_by_role('link', name='Browser granular profile', exact=True).click()
                expect(page.locator('#remote_connect')).to_be_checked()
                expect(page.locator('#chat_access')).to_be_checked()
                expect(page.locator('#system_settings_manage')).to_be_checked()
                expect(page.locator('#cmdb_read')).to_be_checked()
                expect(page.locator('#itsm_report_read')).to_be_checked()
                expect(page.locator('#ipam_read')).to_be_checked()
                page.locator('#remote_connect').uncheck()
                page.locator('#chat_access').uncheck()
                page.get_by_role('button', name='Сохранить', exact=True).click()
                page.get_by_role('link', name='Browser granular profile', exact=True).click()
                expect(page.locator('#remote_connect')).not_to_be_checked()
                expect(page.locator('#chat_access')).not_to_be_checked()
                expect(page.locator('#cmdb_read')).to_be_checked()
                expect(page.locator('#itsm_report_read')).to_be_checked()
                expect(page.locator('#ipam_read')).to_be_checked()
                page.goto(url + '/')
                expect(page.locator('#menu-tree')).to_be_visible()
                expect(page.locator('#menu-tree > li > details[open]')).to_have_count(0)
                canonical = page.locator('#menu-tree a[href="/devices/connections"]')
                expect(canonical).to_have_count(1)
                expect(canonical).not_to_be_visible()
                menu_search = page.locator('#menu-filter')
                menu_search.fill('ssh')
                expect(canonical).to_be_visible()
                expect(page.locator('#menu-tree a[href="/social/marketing/"]')).not_to_be_visible()
                menu_search.fill('nonexistent-route')
                expect(page.get_by_text('Таких пунктов нет')).to_be_visible()
                menu_search.press('Escape')
                expect(canonical).not_to_be_visible()
                menu_search.fill('подключения')
                canonical.hover()
                pin = page.get_by_role('button', name='Добавить в избранное: Подключения · RDP, SSH, VNC')
                pin.click()
                expect(page.get_by_role('button', name='Убрать из избранного: Подключения · RDP, SSH, VNC')).to_have_attribute('aria-pressed', 'true')
                menu_search.fill('')
                expect(page.locator('#menu-favorite-links a[href="/devices/connections"]')).to_be_visible()
                expect(page.locator('#dashboard-favorites nav a[href="/devices/connections"]')).to_be_visible()
                page.locator('#menu-favorite-links a[href="/devices/connections"]').click()
                expect(canonical).to_have_attribute('aria-current', 'page')
                expect(page.locator('#workspace-breadcrumb')).to_contain_text('Сеть и доступ')
                expect(page.locator('#menu-tree > li > details[open]')).to_have_count(1)
                page.get_by_role('button', name='Включить тёмную тему').click()
                expect(page.locator('html')).to_have_attribute('data-theme', 'dark')
                page.goto(url + '/devices/connections?scope=all')
                row = page.locator('article.card').filter(has_text='Test profile').first
                expect(row).to_be_visible()
                bg = row.evaluate("e => getComputedStyle(e).backgroundColor")
                assert bg == 'rgb(26, 34, 48)', bg
                page.goto(url + '/devices/connections?scope=all&unconfigured=1')
                candidate = page.locator('.list-group-item').filter(has_text='Unconfigured synthetic terminal').first
                expect(candidate).to_be_visible()
                assert candidate.evaluate("e => getComputedStyle(e).backgroundColor") == bg
                if os.getenv('WORKSPACE_SCREENSHOTS'):
                    page.screenshot(path=str(Path(os.environ['WORKSPACE_SCREENSHOTS'])/'workspace-dark.png'))
                page.goto(url + '/social/media/')
                expect(page.locator('html')).to_have_attribute('data-theme', 'dark')
                expect(page.locator('#menu-tree a[href="/social/media/"]')).to_have_attribute('aria-current', 'page')
                expect(page.locator('.marketing-legacy-panel')).not_to_be_visible()
                page.locator('.marketing-legacy-tools summary').click()
                expect(page.locator('.marketing-legacy-panel a[href]')).to_have_count(3)
                page.locator('.marketing-legacy-tools summary').click()
                page.get_by_role('button', name='Включить светлую тему').click()
                expect(page.locator('html')).to_have_attribute('data-theme', 'light')
                if os.getenv('WORKSPACE_SCREENSHOTS'):
                    page.screenshot(path=str(Path(os.environ['WORKSPACE_SCREENSHOTS'])/'workspace-light.png'), animations='disabled')
                page.goto(url + '/chat/')
                expect(page.locator('html')).to_have_attribute('data-theme', 'light')
                page.get_by_role('button', name='Включить тёмную тему').click()
                page.goto(url + '/kkm/')
                expect(page.locator('html')).to_have_attribute('data-theme', 'dark')
                expect(page.get_by_role('link', name='← IT Inventory')).to_be_visible()
                expect(page.locator('#global-chat-alerts')).to_have_count(1)
                page.get_by_role('button', name='Включить светлую тему').click()
                page.goto(url + '/devices/connections')
                expect(page.locator('html')).to_have_attribute('data-theme', 'light')
                # Existing monitoring and planned-change modules already record
                # active maintenance observations. Verify their projection in the
                # bounded workspace queue against real PostgreSQL and Chromium.
                with app.app_context():
                    now = utcnow()
                    admin_id = User.query.filter_by(username='admin').one().id
                    creator_id = User.query.filter_by(username='browser_analyst').one().id
                    change = Change(organization_id=oid, creator_id=creator_id, approved_by=admin_id,
                                    status='in_progress', revision=4, title='Fixture change', risk='low',
                                    risk_reason='Fixture', impact='Fixture', plan='Fixture', rollback_plan='Fixture',
                                    checklist=[], created_at=now-timedelta(hours=2), updated_at=now,
                                    approved_at=now-timedelta(minutes=20), window_start=now-timedelta(minutes=10),
                                    started_at=now-timedelta(minutes=9), window_end=now+timedelta(minutes=20))
                    db.session.add(change)
                    db.session.flush()
                    for num in range(12):
                        dev = Device(name=f'Fixture maintenance {num:02}', type='PC', location='Fixture',
                                     organization_id=oid)
                        db.session.add(dev)
                        db.session.flush()
                        db.session.add(DeviceMonitor(device_id=dev.id, organization_id=oid,
                                                     token_hash=f'synthetic-workspace-monitor-{num}', timeout_minutes=5,
                                                     state='down', last_signal=now-timedelta(hours=4)))
                        outage = DeviceOutage(device_id=dev.id, organization_id=oid, reason='timeout',
                                              started_at=now-timedelta(minutes=8))
                        db.session.add_all([outage, ChangeAsset(change_id=change.id, organization_id=oid,
                                                                kind='device', resource_id=str(dev.id), label=dev.name)])
                        db.session.flush()
                        db.session.add(ChangeDeferral(source_kind='device', source_id=outage.id, change_id=change.id,
                                                      organization_id=oid, resource_id=str(dev.id),
                                                      observed_at=outage.started_at, deferred_at=outage.started_at,
                                                      auto_deferred=num % 2 == 0))
                    db.session.add_all([
                        DeviceMonitor(device_id=terminal_id, organization_id=oid, token_hash='synthetic-unexpected-monitor',
                                      timeout_minutes=5, state='down', last_signal=now-timedelta(hours=1)),
                        DeviceOutage(device_id=terminal_id, organization_id=oid, reason='timeout',
                                     started_at=now-timedelta(minutes=55)),
                    ])
                    db.session.commit()
                page.goto(url + '/itsm/workspace/')
                expect(page.get_by_role('heading', name='Рабочее пространство IT')).to_be_visible()
                expect(page.get_by_role('heading', name='Приоритетная очередь')).to_be_visible()
                expect(page.locator('#menu-tree a[href="/itsm/workspace/"]')).to_have_attribute('aria-current', 'page')
                expect(page.get_by_role('heading', name='Заявки HelpDesk')).to_be_visible()
                expect(page.get_by_role('heading', name='Рабочие задачи')).to_be_visible()
                monitor_card = page.locator('article.card').filter(
                    has=page.get_by_role('heading', name='Наблюдаемые устройства', exact=True))
                expect(monitor_card.get_by_text('Нет связи: 13', exact=True)).to_be_visible()
                expect(monitor_card.get_by_text('Из них в активных плановых работах: 12', exact=True)).to_be_visible()
                queue = page.locator('section.card').filter(has=page.get_by_role('heading', name='Приоритетная очередь'))
                monitor_rows = queue.locator('article.list-group-item').filter(
                    has=page.get_by_text('Мониторинг', exact=True))
                expect(monitor_rows).to_have_count(12)
                expect(monitor_rows.first.get_by_role('link', name='Synthetic terminal', exact=True)).to_be_visible()
                expect(monitor_rows.first.locator('.text-bg-danger')).to_be_visible()
                planned_row = monitor_rows.filter(has=page.get_by_role('link', name='Fixture maintenance 00', exact=True))
                expect(planned_row.get_by_text('Агент не на связи · активные плановые работы', exact=False)).to_be_visible()
                expect(planned_row.locator('.text-bg-warning')).to_be_visible()
                page.set_viewport_size({'width': 390, 'height': 844})
                assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                planned_row.get_by_role('link', name='Fixture maintenance 00', exact=True).click()
                expect(page.get_by_role('heading', name='Fixture maintenance 00', exact=True)).to_be_visible()
                expect(page.get_by_text('Плановые работы · автозаявка отложена', exact=True)).to_be_visible()
                page.goto(url + '/itsm/workspace/')
                page.set_viewport_size({'width': 1440, 'height': 900})
                problems_card = page.locator('article.card').filter(has=page.get_by_role('heading', name='Управление проблемами', exact=True))
                expect(problems_card).to_have_count(1)
                expect(problems_card.locator('a[href="/itsm/problems/"]')).to_be_visible()
                problems_card.locator('a[href="/itsm/problems/"]').click()
                expect(page.get_by_role('heading', name='Управление проблемами')).to_be_visible()
                page.goto(url + '/itsm/workspace/')
                page.set_viewport_size({'width': 390, 'height': 844})
                assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
                page.set_viewport_size({'width': 1440, 'height': 900})
                page.goto(url + '/devices/connections')


                page.set_viewport_size({'width': 390, 'height': 844})
                expect(page.get_by_role('button', name='Меню', exact=False)).to_be_visible()
                expect(page.locator('#sidebar-body')).not_to_be_visible()
                page.locator('.menu-toggle').click()
                expect(canonical).to_be_visible()
                page.locator('.menu-toggle').click()
                expect(page.locator('#sidebar-body')).not_to_be_visible()
                if os.getenv('WORKSPACE_SCREENSHOTS'):
                    page.screenshot(path=str(Path(os.environ['WORKSPACE_SCREENSHOTS'])/'workspace-mobile.png'))

                # Previously saved shortcuts cannot reveal links revoked or disabled.
                with app.app_context():
                    db.session.add(ModuleSettings(module_key='devices', display_name='Devices', is_enabled=False))
                    db.session.commit()
                page.set_viewport_size({'width': 1440, 'height': 900})
                page.goto(url + '/')
                expect(page.locator('#menu-tree a[href="/devices/connections"]')).to_have_count(0)
                expect(page.locator('#menu-favorite-links a[href="/devices/connections"]')).to_have_count(0)

                # Switching accounts in the same browser does not share pins.
                context.clear_cookies()
                login('browser_analyst', 'synthetic-browser-pass')
                page.goto(url + '/social/analytics/')
                expect(page.locator('#menu-tree a[href="/social/analytics/"]')).to_be_visible()
                expect(page.locator('#menu-tree a[href="/social/media/"]')).to_have_count(0)
                expect(page.locator('#menu-tree a[href="/roles"]')).to_have_count(0)
                expect(page.locator('#global-chat-alerts')).to_have_count(0)
                expect(page.locator('#menu-tree a[href="/chat/"]')).to_have_count(0)
                expect(page.locator('#menu-favorites')).not_to_be_visible()
                context.clear_cookies()
                login('browser_applicant', 'synthetic-browser-pass')
                expect(page.locator('#menu-tree')).to_have_count(0)
                expect(page.locator('.applicant-header')).to_be_visible()
                expect(page.locator('#global-chat-alerts')).to_have_count(0)
                page.get_by_role('button', name='Включить тёмную тему').click()
                expect(page.locator('html')).to_have_attribute('data-theme', 'dark')
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
    print('PASS: grouped navigation, current section, search, shared favorites, theme continuity, mobile and limited roles.')


if __name__ == '__main__':
    main()
