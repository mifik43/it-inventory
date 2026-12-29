"""Two real browser sessions must not silently overwrite a changed task."""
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
from models import Organization, Permission, Role, Todo, User, UserRole, db
from templates.auth.policy import hash_password


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def edit_form(page):
    form = page.locator('form').filter(has=page.locator('input[name="revision"]'))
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

    with tempfile.TemporaryDirectory(prefix='todo-edit-browser-') as tmp:
        app.instance_path = tmp
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            org = Organization(name='Task browser office')
            db.session.add(org)
            db.session.flush()
            role = Role(name='Task browser managers', permissions=Permission.query.filter(
                Permission.name.in_(['todo_read', 'todo_manage'])).all())
            manager_a = User(username='task_browser_a', organization_id=org.id,
                             password_hash=hash_password('synthetic-task-browser-pass'), is_active=True)
            manager_b = User(username='task_browser_b', organization_id=org.id,
                             password_hash=hash_password('synthetic-task-browser-pass'), is_active=True)
            db.session.add_all([role, manager_a, manager_b])
            db.session.flush()
            db.session.add_all([UserRole(user_id=manager_a.id, role_id=role.id),
                                UserRole(user_id=manager_b.id, role_id=role.id)])
            task = Todo(title='Original task', description='Initial input', organization_id=org.id,
                        created_by_id=manager_a.id, status='новая', priority='средний', is_completed=False)
            db.session.add(task)
            db.session.commit()
            task_id = task.id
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

                def login(username, viewport):
                    context = browser.new_context(viewport=viewport, service_workers='block')
                    context.route('**/*', lambda route: route.continue_()
                                  if route.request.url.startswith(origin + '/') else route.abort())
                    page = context.new_page()
                    page.goto(origin + '/users/login')
                    page.locator('[name=username]').fill(username)
                    page.locator('[name=password]').fill('synthetic-task-browser-pass')
                    page.get_by_role('button', name='Войти', exact=True).click()
                    page.goto(origin + f'/edit_todo/{task_id}')
                    return context, page

                a_context, a = login('task_browser_a', {'width': 1280, 'height': 800})
                b_context, b = login('task_browser_b', {'width': 390, 'height': 844})
                a_form, b_form = edit_form(a), edit_form(b)
                old_revision = a_form.locator('input[name=revision]').input_value()
                expect(b_form.locator('input[name=revision]')).to_have_value(old_revision)
                a_form.locator('input[name=title]').fill('Completed task')
                a_form.locator('textarea[name=description]').fill('First user notes')
                a_form.locator('select[name=status]').select_option('выполнена')
                a_form.get_by_role('button', name='Сохранить изменения', exact=True).click()
                expect(a.get_by_role('heading', name='Задачи IT-отдела', exact=True)).to_be_visible()
                b_form.locator('input[name=title]').fill('Second user draft')
                b_form.locator('textarea[name=description]').fill('Keep my draft text')
                b_form.locator('select[name=status]').select_option('новая')
                with b.expect_navigation() as conflict:
                    b_form.get_by_role('button', name='Сохранить изменения', exact=True).click()
                assert conflict.value.status == 409
                alert = b.get_by_role('alert').filter(has_text='Задача была изменена')
                expect(alert).to_be_visible()
                expect(b_form.locator('input[name=title]')).to_have_value('Second user draft')
                expect(b_form.locator('textarea[name=description]')).to_have_value('Keep my draft text')
                expect(b_form.get_by_role('button', name='Сохранить изменения', exact=True)).to_be_disabled()
                expect(b_form.locator('input[name=revision]')).to_have_value(old_revision)
                with app.app_context():
                    row = db.session.get(Todo, task_id)
                    assert row.title == 'Completed task' and row.is_completed and row.completed_at
                with b.expect_popup() as popup:
                    alert.get_by_role('link', name='Актуальная версия (в новой вкладке)', exact=True).click()
                current = popup.value
                current_form = edit_form(current)
                expect(current_form.locator('input[name=title]')).to_have_value('Completed task')
                expect(current_form.locator('select[name=status]')).to_have_value('выполнена')
                assert current_form.locator('input[name=revision]').input_value() != old_revision
                current_form.locator('textarea[name=description]').fill('First user notes + reviewed draft')
                current_form.get_by_role('button', name='Сохранить изменения', exact=True).click()
                with app.app_context():
                    row = db.session.get(Todo, task_id)
                    assert row.title == 'Completed task' and row.is_completed
                    assert row.description == 'First user notes + reviewed draft'
                expect(b_form.locator('textarea[name=description]')).to_have_value('Keep my draft text')
                a_context.close()
                b_context.close()
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=10)
            with app.app_context():
                db.session.remove()
                db.drop_all()
    print('Task stale-edit conflict desktop/mobile browser workflow passed')


if __name__ == '__main__':
    main()
