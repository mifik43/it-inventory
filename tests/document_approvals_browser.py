"""Approval queue through the real application and disposable PostgreSQL."""
import os
import sys
import tempfile
from datetime import UTC, datetime, timedelta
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
    Document,
    DocumentApprovalRoute,
    DocumentApprovalStep,
    Organization,
    Permission,
    Role,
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
    if (os.getenv('ALLOW_DESTRUCTIVE_TEST_DB') != '1'
            or database.database != os.getenv('TEST_DATABASE_NAME', 'test_db')
            or database.host not in {'localhost', '127.0.0.1', '::1'}):
        raise RuntimeError('Browser regression requires the isolated test database.')
    from app import app
    from templates.base.database_helper import init_db

    with tempfile.TemporaryDirectory(prefix='document-approvals-browser-') as tmp:
        app.instance_path = tmp
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            local, other = Organization(name='Approval office'), Organization(name='Other office')
            db.session.add_all([local, other])
            db.session.flush()
            manager = Role(name='Document browser manager',
                           permissions=Permission.query.filter_by(name='documents_manage').all())
            approval = Role(name='Document browser approver',
                            permissions=Permission.query.filter_by(name='documents_approve').all())
            author = User(username='docs_browser_author', organization_id=local.id,
                          password_hash=hash_password('synthetic-doc-browser-pass'), is_active=True)
            approver = User(username='docs_browser_approver', organization_id=local.id,
                            password_hash=hash_password('synthetic-doc-browser-pass'), is_active=True)
            db.session.add_all([manager, approval, author, approver])
            db.session.flush()
            db.session.add_all([UserRole(user_id=author.id, role_id=manager.id),
                                UserRole(user_id=approver.id, role_id=approval.id)])
            now = datetime.now(UTC).replace(tzinfo=None)

            def pending(title, due, organization_id=local.id):
                doc = Document(title=title, author_id=author.id, organization_id=organization_id,
                               status='on_approval')
                db.session.add(doc)
                db.session.flush()
                route = DocumentApprovalRoute(document_id=doc.id, created_by=author.id, status='active')
                db.session.add(route)
                db.session.flush()
                db.session.add(DocumentApprovalStep(route_id=route.id, approver_id=approver.id,
                    status='pending', order_index=0, due_at=due, created_at=now))

            for index in range(26):
                pending(f'Approval fixture {index:02d}', now + timedelta(days=index+1))
            pending('Expired approval fixture', now - timedelta(hours=1))
            pending('No deadline fixture', None)
            pending('Foreign approval fixture', now - timedelta(days=1), other.id)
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
                context = browser.new_context(viewport={'width': 1280, 'height': 800}, service_workers='block')
                context.route('**/*', lambda route: route.continue_()
                              if route.request.url.startswith(origin + '/') else route.abort())
                page = context.new_page()
                page.goto(origin + '/users/login')
                page.locator('[name=username]').fill('docs_browser_approver')
                page.locator('[name=password]').fill('synthetic-doc-browser-pass')
                page.get_by_role('button', name='Войти', exact=True).click()
                page.goto(origin + '/documents/my-approvals')
                table = page.locator('table').filter(has=page.get_by_role('columnheader', name='Срок (UTC)', exact=True))
                expect(table).to_have_count(1)
                expect(table.locator('tbody tr')).to_have_count(25)
                expect(table.locator('tbody tr').first).to_contain_text('Expired approval fixture')
                expect(table.get_by_text('Просрочено', exact=True)).to_be_visible()
                expect(table.get_by_text('Foreign approval fixture', exact=True)).to_have_count(0)
                expect(table.get_by_text('No deadline fixture', exact=True)).to_have_count(0)
                page.get_by_role('navigation', name='Страницы списка').get_by_role('link', name='Дальше', exact=True).click()
                expect(table.locator('tbody tr')).to_have_count(3)
                expect(table.get_by_text('No deadline fixture', exact=True)).to_be_visible()
                page.set_viewport_size({'width': 390, 'height': 844})
                form = page.get_by_role('form', name='Размер страницы согласований')
                expect(form).to_have_count(1)
                form.get_by_role('combobox', name='Записей на странице').select_option('50')
                form.get_by_role('button', name='Применить', exact=True).click()
                expect(table.locator('tbody tr')).to_have_count(28)
                expect(table.get_by_text('Foreign approval fixture', exact=True)).to_have_count(0)
                context.close()
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=10)
            with app.app_context():
                db.session.remove()
                db.drop_all()
    print('Document approval queue desktop/mobile browser workflow passed')


if __name__ == '__main__':
    main()
