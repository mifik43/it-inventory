"""Real Chromium workflow against isolated synthetic HelpDesk users and an in-memory DB."""
import os
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from pytest import MonkeyPatch
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ.setdefault('SECRET_KEY', 'sla-browser-fixture-only')
os.environ.setdefault('INITIAL_ADMIN_PASSWORD', 'synthetic-test-password')

from tests.test_helpdesk import app as fixture_app, login
from tests.test_resolution_sla import Clock


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    with tempfile.TemporaryDirectory(prefix='it-helpdesk-browser-') as tmp, MonkeyPatch.context() as mp:
        Clock.now = datetime(2026, 12, 26, 6, 0)
        mp.setattr('templates.helpdesk.routes.datetime', Clock)
        mp.setattr('templates.helpdesk.workflow.datetime', Clock)
        fixture = fixture_app.__wrapped__(Path(tmp))
        app = next(fixture)
        server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
        base = f'http://127.0.0.1:{server.server_port}'
        app.config['PUBLIC_ORIGIN'] = base
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                args = {'headless': True, 'args': ['--no-sandbox']}
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                    args['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser = pw.chromium.launch(**args)

                def page_for(uid, org, mobile=False):
                    client = login(app, uid, org)
                    context = browser.new_context(viewport={'width': 390, 'height': 844} if mobile else
                                                  {'width': 1360, 'height': 900}, service_workers='block')
                    context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(base+'/')
                                  else route.abort())
                    context.add_cookies([{'name': 'session', 'value': client.get_cookie('session').value,
                                          'url': base, 'httpOnly': True, 'sameSite': 'Lax'}])
                    return context.new_page()

                employee = page_for(1, 1, mobile=True)
                technician = page_for(2, 1)
                outsider = page_for(4, 2)
                employee.goto(base+'/helpdesk/new')
                employee.locator('#title').fill('Browser SLA incident')
                employee.locator('#description').fill('Synthetic incident')
                employee.locator('#priority').select_option('critical')
                expect(employee.locator('#priority option:checked')).to_contain_text('решение 4 ч')
                employee.get_by_role('button', name='Создать заявку').click()
                expect(employee.get_by_text('Решить до', exact=False)).to_be_visible()
                path = employee.url
                assert outsider.goto(path).status == 404

                technician.goto(path)
                technician.locator('#status').select_option('waiting')
                technician.locator('#comment').fill('Waiting for details')
                technician.get_by_role('button', name='Сохранить и уведомить').click()
                Clock.now += timedelta(hours=5)

                technician.goto(base+'/helpdesk/')
                technician.get_by_role('link', name='Просрочено решение', exact=True).click()
                expect(technician.get_by_role('link', name='Browser SLA incident', exact=False)).to_be_visible()
                outsider.goto(base+'/helpdesk/?view=resolution_overdue')
                expect(outsider.get_by_role('link', name='Browser SLA incident', exact=False)).to_have_count(0)
                technician.get_by_role('link', name='Browser SLA incident', exact=False).click()
                expect(technician.get_by_text('Решение просрочено', exact=False)).to_be_visible()
                technician.locator('#status').select_option('resolved')
                technician.locator('#resolution').fill('Repaired')
                technician.get_by_role('button', name='Сохранить и уведомить').click()
                expect(technician.get_by_text('Решена с опозданием', exact=True)).to_be_visible()
                technician.goto(base+'/helpdesk/?view=all')
                technician.locator('[name=sla]').select_option('late')
                technician.get_by_role('button', name='Найти').click()
                expect(technician.get_by_role('link', name='Browser SLA incident', exact=False)).to_be_visible()

                employee.goto(path)
                employee.locator('#status').select_option('in_progress')
                employee.locator('#comment').fill('Still failing')
                employee.get_by_role('button', name='Сохранить и уведомить').click()
                expect(employee.get_by_text('Решение просрочено', exact=False)).to_be_visible()
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
            try:
                next(fixture)
            except StopIteration:
                pass
    print('HelpDesk SLA browser smoke passed: creation, waiting, overdue queue, late solution, reopened, organization isolation.')


if __name__ == '__main__':
    main()
