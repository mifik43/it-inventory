"""Browser regression for HelpDesk analytics on synthetic organization data."""
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ.setdefault('SECRET_KEY', 'statistics-browser-synthetic-only')
os.environ.setdefault('INITIAL_ADMIN_PASSWORD', 'synthetic-only')
from models import db
from tests.test_helpdesk import app as helpdesk_fixture, login
from tests.test_helpdesk_statistics import seed


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    with tempfile.TemporaryDirectory(prefix='it-helpdesk-stats-') as tmp:
        fixture = helpdesk_fixture.__wrapped__(Path(tmp))
        app = next(fixture)
        with app.app_context():
            now = datetime.now(UTC).replace(tzinfo=None)
            seed(1, now, days=2, status='resolved', response=30, resolution=120, assignee=2)
            seed(1, now, days=12, status='new', assignee=2)
            seed(2, now, days=1, status='new', assignee=4)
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

                def page_for(user_id):
                    context = browser.new_context(viewport={'width': 390, 'height': 844},
                                                  service_workers='block')
                    context.route('**/*', lambda route: route.continue_()
                                  if route.request.url.startswith(url + '/') else route.abort())
                    context.add_cookies([{'name': 'session', 'value': login(app, user_id).get_cookie('session').value,
                                          'url': url, 'httpOnly': True, 'sameSite': 'Lax'}])
                    return context.new_page()

                staff = page_for(2)
                staff.goto(url + '/helpdesk/')
                staff.get_by_role('link', name='Статистика').click()
                expect(staff.get_by_role('heading', name='Статистика HelpDesk')).to_be_visible()
                expect(staff.get_by_text('Org1', exact=True)).to_be_visible()
                expect(staff.get_by_text('Org2', exact=True)).to_have_count(0)
                expect(staff.get_by_text('confidential-body-not-in-statistics')).to_have_count(0)
                staff.get_by_role('link', name='7 дней', exact=True).click()
                expect(staff.locator('[aria-current=page]')).to_have_text('7 дней')
                expect(staff.get_by_text('100%', exact=True)).to_have_count(2)
                staff.get_by_role('link', name='30 дней', exact=True).click()
                expect(staff.locator('[aria-current=page]')).to_have_text('30 дней')
                expect(staff.get_by_text('50%', exact=True)).to_have_count(2)
                applicant = page_for(1)
                applicant.goto(url + '/helpdesk/')
                expect(applicant.get_by_role('link', name='Статистика')).to_have_count(0)
                assert applicant.goto(url + '/helpdesk/statistics').status == 403
                browser.close()
            print('PASS: HelpDesk statistics navigation, time filters, SLA ratios, organization isolation and applicant restrictions.')
        finally:
            server.shutdown()
            thread.join(timeout=3)
            fixture.close()


if __name__ == '__main__':
    main()
