"""Exercise Kanban drag proposals and explicit move confirmation in Chromium."""
import os
import sys
import tempfile
from pathlib import Path
from threading import Thread

from jinja2 import ChoiceLoader, DictLoader
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
from models import Ticket, TicketEvent, db
from tests.test_helpdesk import app as app_fixture
from tests.test_helpdesk import login, submit


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    with tempfile.TemporaryDirectory(prefix='helpdesk-board-test-') as tmp:
        fixture = app_fixture.__wrapped__(Path(tmp))
        app = next(fixture)
        app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '''<!doctype html><html><head><meta name="viewport" content="width=device-width, initial-scale=1"><style>body{font-family:sans-serif;--bg-hover:#f1f5f9;--bg-card:#fff;--text-primary:#111827;--text-muted:#475569;--border-color:#d1d5db}.card{padding:10px}.btn{padding:5px}.form-control,.form-select{max-width:100%;width:100%;box-sizing:border-box}</style>{% block styles %}{% endblock %}</head><body>{% block content %}{% endblock %}{% block scripts %}{% endblock %}</body></html>'''}), app.jinja_loader])
        owner, technician = login(app, 1), login(app, 2)
        result = submit(owner, title='Synthetic printer', site_id=1, device_id=1)
        assert result.status_code == 302
        ticket_id = int(result.location.rsplit('/', 1)[-1])
        other = login(app, 3)
        server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f'http://127.0.0.1:{server.server_port}'
        try:
            with sync_playwright() as pw:
                args = {'headless': True, 'args': ['--no-sandbox']}
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                    args['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser = pw.chromium.launch(**args)
                context = browser.new_context(viewport={'width': 1400, 'height': 850})
                context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(base + '/') else route.abort())
                context.add_cookies([{'name': 'session', 'value': technician.get_cookie('session').value, 'url': base}])
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto(base + '/helpdesk/')
                page.get_by_role('combobox', name='Порядок заявок').select_option('oldest')
                page.get_by_role('button', name='Найти').click()
                expect(page.get_by_role('combobox', name='Порядок заявок')).to_have_value('oldest')
                page.get_by_role('link', name='Канбан-доска').click()
                expect(page.get_by_role('combobox', name='Порядок заявок')).to_have_value('oldest')
                page.get_by_role('combobox', name='Порядок заявок').select_option('deadline')
                page.locator('select[name=view]').select_option('all')
                page.get_by_role('button', name='Найти').click()
                expect(page.get_by_role('combobox', name='Порядок заявок')).to_have_value('deadline')
                card = page.locator(f'#kanban-new [data-kanban-ticket="{ticket_id}"]')
                expect(card).to_be_visible()
                card.drag_to(page.locator('#kanban-waiting'))
                expect(page.locator('#kanban-dialog')).to_be_visible()
                expect(page.locator('#kanban-target')).to_have_value('waiting')
                expect(page.locator('#kanban-comment')).to_have_attribute('required', '')
                with app.app_context():
                    assert db.session.get(Ticket, ticket_id).status == 'new'
                    assert TicketEvent.query.filter_by(ticket_id=ticket_id).count() == 1
                page.locator('#kanban-comment').fill('Which cable is connected?')
                page.locator('#kanban-confirm').click()
                waiting = page.locator(f'#kanban-waiting [data-kanban-ticket="{ticket_id}"]')
                expect(waiting).to_be_visible()
                expect(page.locator('#kanban-dialog')).to_be_hidden()
                expect(page.get_by_role('combobox', name='Порядок заявок')).to_have_value('deadline')
                with app.app_context():
                    assert db.session.get(Ticket, ticket_id).status == 'waiting'
                    assert TicketEvent.query.filter_by(ticket_id=ticket_id).count() == 2
                # The touch/keyboard-friendly explicit control works without dragging.
                page.set_viewport_size({'width': 390, 'height': 844})
                assert page.locator('.kanban-grid').evaluate("el => getComputedStyle(el).gridTemplateColumns.split(' ').length") == 1
                waiting.get_by_role('button', name='Переместить').click()
                page.locator('#kanban-target').select_option('resolved')
                expect(page.locator('#kanban-resolution')).to_be_visible()
                expect(page.locator('#kanban-resolution')).to_have_attribute('required', '')
                page.locator('#kanban-resolution').fill('Synthetic cable replaced.')
                page.locator('#kanban-confirm').click()
                expect(page.locator(f'#kanban-resolved [data-kanban-ticket="{ticket_id}"]')).to_be_visible()
                with app.app_context():
                    row = db.session.get(Ticket, ticket_id)
                    assert row.status == 'resolved' and row.resolution == 'Synthetic cable replaced.'
                context.add_cookies([{'name': 'session', 'value': other.get_cookie('session').value, 'url': base}])
                page.goto(base + '/helpdesk/board')
                expect(page.locator('[data-kanban-ticket]')).to_have_count(0)
                assert not errors, errors
                browser.close()
                print('PASS: existing HelpDesk entry, drag proposes without mutation, required waiting comment, confirmed workflow event, mobile move control, required resolution, private requester visibility.')
        finally:
            server.shutdown()
            thread.join(timeout=3)
            try:
                next(fixture)
            except StopIteration:
                pass


if __name__ == '__main__':
    main()
