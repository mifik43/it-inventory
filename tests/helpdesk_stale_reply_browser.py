"""A stale reply remains copyable after another session closes the ticket."""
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
    Organization,
    Permission,
    Role,
    Ticket,
    TicketEvent,
    User,
    UserRole,
    db,
)
from templates.auth.policy import hash_password


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def reply_form(page):
    form = page.locator('form').filter(has=page.locator('textarea[name="comment"]'))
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

    with tempfile.TemporaryDirectory(prefix='helpdesk-stale-browser-') as tmp:
        app.instance_path = tmp
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            org = Organization(name='Support browser office')
            db.session.add(org)
            db.session.flush()
            submitter = Role(name='Browser applicant', permissions=Permission.query.filter_by(name='helpdesk_submit').all())
            staff_role = Role(name='Browser support', permissions=Permission.query.filter_by(name='helpdesk_manage').all())
            applicant = User(username='stale_reply_applicant', organization_id=org.id,
                             password_hash=hash_password('synthetic-stale-reply-pass'), is_active=True)
            technician = User(username='stale_reply_staff', organization_id=org.id,
                              password_hash=hash_password('synthetic-stale-reply-pass'), is_active=True)
            db.session.add_all([submitter, staff_role, applicant, technician])
            db.session.flush()
            db.session.add_all([UserRole(user_id=applicant.id, role_id=submitter.id),
                                UserRole(user_id=technician.id, role_id=staff_role.id)])
            now = datetime.now(UTC).replace(tzinfo=None)
            ticket = Ticket(title='Synthetic closed conflict', description='Synthetic issue', organization_id=org.id,
                            requester_id=applicant.id, assignee_id=technician.id, status='resolved', priority='normal',
                            resolution='Already repaired', created_at=now, updated_at=now, first_response_at=now,
                            response_due_at=now+timedelta(hours=1), resolution_due_at=now+timedelta(hours=24),
                            resolved_at=now)
            db.session.add(ticket)
            db.session.flush()
            db.session.add(TicketEvent(ticket_id=ticket.id, author_id=technician.id, created_at=now,
                                       changes='Решена', resolution='Already repaired'))
            db.session.commit()
            ticket_id = ticket.id
        server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
        origin = f'http://127.0.0.1:{server.server_port}'
        path = origin + f'/helpdesk/{ticket_id}'
        app.config['PUBLIC_ORIGIN'] = origin
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                args = {'headless': True, 'args': ['--no-sandbox', '--disable-dev-shm-usage']}
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                    args['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser = pw.chromium.launch(**args)

                def login(viewport):
                    context = browser.new_context(viewport=viewport, service_workers='block')
                    context.route('**/*', lambda route: route.continue_()
                                  if route.request.url.startswith(origin + '/') else route.abort())
                    page = context.new_page()
                    page.goto(origin + '/users/login')
                    page.locator('[name=username]').fill('stale_reply_applicant')
                    page.locator('[name=password]').fill('synthetic-stale-reply-pass')
                    page.get_by_role('button', name='Войти', exact=True).click()
                    page.goto(path)
                    return context, page

                first_context, first = login({'width': 1280, 'height': 800})
                second_context, second = login({'width': 390, 'height': 844})
                first_form, second_form = reply_form(first), reply_form(second)
                old_version = first_form.locator('input[name=version]').input_value()
                expect(second_form.locator('input[name=version]')).to_have_value(old_version)
                second_form.locator('textarea[name=comment]').fill('Keep this unsent draft')
                second_form.locator('select[name=status]').select_option('in_progress')
                first_form.locator('select[name=status]').select_option('closed')
                first_form.get_by_role('button', name='Сохранить и уведомить', exact=True).click()
                expect(first.get_by_role('button', name='Сохранить и уведомить', exact=True)).to_have_count(0)
                with second.expect_navigation() as conflict:
                    second_form.get_by_role('button', name='Сохранить и уведомить', exact=True).click()
                assert conflict.value.status == 409
                draft = second.get_by_role('region', name='Черновик не отправлен')
                expect(draft).to_be_visible()
                expect(draft.get_by_label('Неотправленный комментарий')).to_have_value('Keep this unsent draft')
                expect(second.locator('input[name=version]')).to_have_count(0)
                expect(second.get_by_role('button', name='Сохранить и уведомить', exact=True)).to_have_count(0)
                with second.expect_popup() as popup:
                    draft.get_by_role('link', name='Открыть актуальную заявку (в новой вкладке)', exact=True).click()
                current = popup.value
                expect(current.get_by_role('heading', name=f'№{ticket_id} · Synthetic closed conflict')).to_be_visible()
                expect(current.get_by_role('heading', name='Черновик не отправлен')).to_have_count(0)
                expect(draft.get_by_label('Неотправленный комментарий')).to_have_value('Keep this unsent draft')
                with app.app_context():
                    row = db.session.get(Ticket, ticket_id)
                    assert row.status == 'closed' and row.resolution == 'Already repaired'
                    assert TicketEvent.query.filter_by(ticket_id=ticket_id).count() == 2
                first_context.close()
                second_context.close()
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=10)
            with app.app_context():
                db.session.remove()
                db.drop_all()
    print('HelpDesk stale reply desktop/mobile browser workflow passed')


if __name__ == '__main__':
    main()
