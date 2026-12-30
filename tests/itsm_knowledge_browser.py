"""Existing HelpDesk solution handoff in Chromium; disposable PostgreSQL only."""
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
from templates.itsm.common import utcnow
from templates.itsm.models import HelpdeskSolution, HelpdeskSolutionReuse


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

    password = 'synthetic-knowledge-regression-pass'
    with tempfile.TemporaryDirectory(prefix='knowledge-handoff-browser-') as tmp:
        app.instance_path = tmp
        with app.app_context():
            db.drop_all()
            db.create_all()
            init_db(app)
            org = Organization(name='Knowledge fixture office')
            db.session.add(org)
            db.session.flush()
            staff = {}
            for key, extra in [('author', ['itsm_knowledge_manage']), ('reviewer', ['itsm_knowledge_approve']),
                               ('reader', [])]:
                rights = ['helpdesk_manage', 'itsm_knowledge_read', *extra]
                role = Role(name='Knowledge fixture '+key,
                            permissions=Permission.query.filter(Permission.name.in_(rights)).all())
                user = User(username='knowledge_'+key, organization_id=org.id, is_active=True,
                            password_hash=hash_password(password))
                db.session.add_all([role, user])
                db.session.flush()
                db.session.add(UserRole(user_id=user.id, role_id=role.id))
                staff[key] = user
            now = utcnow()
            ids = []
            for name in ('Printer fixture source', 'Printer fixture target', 'Printer fixture alternate'):
                row = Ticket(organization_id=org.id, requester_id=staff['author'].id, title=name,
                             description='Synthetic issue', resolution='Synthetic repair', priority='normal',
                             status='closed', created_at=now-timedelta(hours=4), updated_at=now,
                             response_due_at=now-timedelta(hours=3), resolved_at=now-timedelta(hours=2),
                             closed_at=now-timedelta(hours=1))
                db.session.add(row)
                db.session.flush()
                db.session.add(TicketEvent(ticket_id=row.id, author_id=staff['author'].id,
                                           created_at=row.closed_at, changes='Synthetic closed event'))
                ids.append(row.id)
            db.session.commit()
            source_id, target_id, alternate_id = ids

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
                    page.locator('[name=username]').fill('knowledge_'+key)
                    page.locator('[name=password]').fill(password)
                    page.get_by_role('button', name='Войти', exact=True).click()
                    return page

                author, reviewer, reader = login('author'), login('reviewer'), login('reader', 390)

                def hint(page):
                    return page.get_by_role('region', name='База решений ITSM')

                def approve(card):
                    reviewer.goto(card)
                    reviewer.locator('input[name=confirmed]').check()
                    reviewer.get_by_role('button', name='Одобрить для внутреннего использования').click()
                    expect(reviewer.get_by_text('Подтверждённых повторных применений', exact=False)).to_be_visible()

                def publish(tid, title):
                    author.goto(origin+f'/helpdesk/{tid}')
                    hint(author).get_by_role('link', name='Подготовить проверяемое решение по закрытой заявке').click()
                    author.locator('input[name=title]').fill(title)
                    author.locator('input[name=keywords]').fill('printer rollers paper')
                    author.locator('textarea[name=solution]').fill('Inspect the paper path and test the printer.')
                    author.locator('input[name=safe_confirmation]').check()
                    author.get_by_role('button', name='Сохранить черновик').click()
                    expect(author.get_by_role('heading', name=title, exact=True)).to_be_visible()
                    card = author.url
                    approve(card)
                    return card

                card = publish(source_id, 'Printer roller solution')
                publish(alternate_id, 'Printer cable solution')
                detail = origin+f'/helpdesk/{target_id}'
                chat = origin+f'/helpdesk/chats/{target_id}'
                author.goto(detail)
                expect(hint(author).get_by_role('button', name='Связать с решением', exact=True)).to_have_count(2)
                candidate = hint(author).locator('li').filter(has=author.get_by_role('link', name='Printer roller solution'))
                candidate.locator('input[name=confirmed]').check()
                candidate.get_by_role('button', name='Связать с решением', exact=True).click()
                expect(author.get_by_text('Подтверждённых повторных применений этой редакции: 1')).to_be_visible()
                author.goto(detail)
                expect(hint(author).get_by_text('Подтверждённое решение по заявке:', exact=True)).to_be_visible()
                expect(hint(author).get_by_role('link', name='Printer roller solution')).to_be_visible()
                expect(hint(author).locator('form')).to_have_count(0)
                expect(hint(author).get_by_role('link', name='Подготовить проверяемое решение по закрытой заявке')).to_have_count(0)

                author.goto(card)
                author.get_by_role('link', name='Изменить / новый черновик').click()
                author.locator('input[name=title]').fill('Network routing remedy')
                author.locator('input[name=keywords]').fill('network cable route')
                author.locator('input[name=safe_confirmation]').check()
                author.get_by_role('button', name='Сохранить черновик').click()
                author.goto(chat)
                expect(hint(author).get_by_text('Повторное подтверждение пока недоступно.')).to_be_visible()
                expect(hint(author).locator('form')).to_have_count(0)
                reader.goto(detail)
                expect(reader.get_by_role('link', name='Network routing remedy')).to_have_count(0)

                approve(card)
                author.set_viewport_size({'width': 390, 'height': 844})
                author.goto(chat)
                expect(hint(author).get_by_role('link', name='Network routing remedy')).to_be_visible()
                expect(hint(author).get_by_role('button', name='Связать с решением', exact=True)).to_have_count(0)
                expect(hint(author).locator('input[name=version]')).to_have_value('4')
                assert hint(author).evaluate('(el) => el.scrollWidth <= el.clientWidth + 1')
                hint(author).locator('input[name=confirmed]').check()
                hint(author).get_by_role('button', name='Повторно подтвердить связь').click()
                expect(author.get_by_text('Подтверждённых повторных применений этой редакции: 1')).to_be_visible()
                reader.goto(detail)
                expect(hint(reader).get_by_role('link', name='Network routing remedy')).to_be_visible()
                expect(hint(reader).locator('form')).to_have_count(0)
                with app.app_context():
                    relation = HelpdeskSolutionReuse.query.one()
                    assert relation.ticket_id == target_id and relation.solution_version == 4
                    assert Ticket.query.count() == TicketEvent.query.count() == 3
                    assert HelpdeskSolution.query.count() == 2
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=10)
            with app.app_context():
                db.session.remove()
                db.drop_all()
    print('HelpDesk knowledge handoff desktop/mobile browser workflow passed')


if __name__ == '__main__':
    main()
