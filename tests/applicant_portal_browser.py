"""Real application shell, role-only applicant, staff reply and close in Chromium."""
import os
import sys
import tempfile
from pathlib import Path
from threading import Thread
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ['MONITOR_WATCHDOG'] = 'false'

from config import config
from models import Organization, Role, User, UserRole, db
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
    from templates.roles.database_roles import create_roles_tables
    from templates.base.database_helper import init_db

    with tempfile.TemporaryDirectory(prefix='applicant-browser-') as tmp:
        app.instance_path = tmp
        with app.app_context():
            # Disposable CI database only, same guard as the test fixture.
            db.drop_all()
            db.create_all()
            init_db(app)
            create_roles_tables(db.session)
            org = Organization(name='Synthetic support office')
            db.session.add(org)
            db.session.flush()
            role = Role.query.filter_by(name='Заявитель HelpDesk').one()
            for username in ('browser_owner', 'browser_peer'):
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

                def login(username, password, width):
                    context = browser.new_context(viewport={'width': width, 'height': 850}, service_workers='block')
                    context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(url + '/') else route.abort())
                    page = context.new_page()
                    page.goto(url + '/users/login')
                    page.locator('[name=username]').fill(username)
                    page.locator('[name=password]').fill(password)
                    page.get_by_role('button', name='Войти', exact=True).click()
                    return page

                owner = login('browser_owner', 'synthetic-browser-pass', 390)
                expect(owner.get_by_role('heading', name='Здравствуйте, browser_owner!')).to_be_visible()
                expect(owner.locator('.sidebar')).to_have_count(0)
                assert owner.evaluate("typeof bootstrap !== 'undefined'")
                assert owner.request.get(url + '/static/vendor/bootstrap/bootstrap.min.css').status == 200
                assert owner.request.get(url + '/static/vendor/socketio/socket.io.min.js').status == 404
                owner.get_by_role('link', name='Подать заявку').last.click()
                expect(owner.locator('#device_id')).to_have_count(0)
                expect(owner.locator('#requester_id')).to_have_count(0)
                subject = 'Browser applicant ' + uuid4().hex[:8]
                owner.locator('#title').fill(subject)
                owner.locator('#description').fill('Синтетическое обращение')
                owner.get_by_role('button', name='Создать и открыть чат').click()
                expect(owner.locator('#support-messages')).to_contain_text('Синтетическое обращение')
                direct = owner.url
                peer = login('browser_peer', 'synthetic-browser-pass', 1000)
                expect(peer.get_by_role('heading', name='Здравствуйте, browser_peer!')).to_be_visible()
                expect(peer.locator('body')).not_to_contain_text(subject)
                assert peer.goto(direct).status == 404
                assert peer.goto(url + '/users/admin').status == 403
                staff = login('admin', os.environ['INITIAL_ADMIN_PASSWORD'], 1280)
                staff.goto(direct)
                staff.get_by_role('button', name='Принять в работу').click()
                staff.locator('#support-comment').fill('Проверили заявку')
                staff.get_by_role('button', name='Отправить').click()
                owner.bring_to_front()
                expect(owner.locator('#support-messages')).to_contain_text('Проверили заявку', timeout=15000)
                staff.get_by_text('Решить заявку и завершить диалог', exact=True).click()
                staff.get_by_label('Что сделано').fill('Исправлено')
                staff.get_by_role('button', name='Подтвердить решение').click()
                owner.bring_to_front()
                expect(owner.locator('#support-status')).to_contain_text('Диалог завершён', timeout=15000)
                owner.goto(url + '/helpdesk/portal')
                expect(owner.get_by_role('link', name='Выполненные: 1')).to_be_visible()
                expect(owner.get_by_role('link', name='Выполненные: 1')).to_have_attribute('href', '/helpdesk/?view=done')
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
    print('PASS: role-only applicant portal, own tickets, responsive shell, live support and completion.')


if __name__ == '__main__':
    main()
