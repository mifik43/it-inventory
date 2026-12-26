"""Synthetic Chromium workflow: warranty, maintenance plan and replacement report."""
import os
import sys
from datetime import timedelta
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from pytest import MonkeyPatch
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ.setdefault('SECRET_KEY', 'asset-prevention-browser-synthetic-only')
os.environ.setdefault('INITIAL_ADMIN_PASSWORD', 'synthetic-only')
from templates.deadlines.service import today
from tests.test_deadlines import admin as admin_fixture
from tests.test_sites import app as site_fixture, login


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    patch = MonkeyPatch()
    fixture = site_fixture.__wrapped__(patch)
    app = next(fixture)
    admin = admin_fixture.__wrapped__(app)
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

            def page_for(client, width):
                context = browser.new_context(viewport={'width': width, 'height': 850}, service_workers='block')
                context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(url + '/') else route.abort())
                context.add_cookies([{'name': 'session', 'value': client.get_cookie('session').value,
                                      'url': url, 'httpOnly': True, 'sameSite': 'Lax'}])
                return context.new_page()

            page = page_for(admin, 1280)
            page.goto(url + '/deadlines/')
            page.get_by_role('link', name='План по технике').click()
            expect(page.get_by_role('heading', name='Профилактика и замена техники')).to_be_visible()
            expect(page.get_by_role('link', name='Router1')).to_be_visible()
            expect(page.get_by_role('link', name='Router2')).to_have_count(0)
            page.get_by_role('link', name='Добавить гарантию').click()
            expect(page.get_by_role('combobox', name='Тип', exact=True)).to_have_value('warranty')
            expect(page.get_by_role('combobox', name='Устройство', exact=True)).to_have_value('1')
            due = today() + timedelta(days=10)
            page.locator('input[name=due_on]').fill(due.isoformat())
            page.get_by_role('button', name='Сохранить').click()
            expect(page.get_by_role('heading', name='Гарантия: Router1')).to_be_visible()
            page.get_by_role('link', name='План по технике').click()
            expect(page.get_by_role('link', name=due.strftime('%d.%m.%Y'))).to_be_visible()
            page.get_by_role('link', name='Планировать замену').click()
            expect(page.get_by_role('combobox', name='Тип', exact=True)).to_have_value('replacement')
            replace = today() + timedelta(days=200)
            page.locator('input[name=due_on]').fill(replace.isoformat())
            page.get_by_role('button', name='Сохранить').click()
            page.get_by_role('link', name='План по технике').click()
            page.get_by_role('combobox', name='Вид срока').select_option('replacement')
            page.get_by_role('combobox', name='Фильтр').select_option('soon')
            page.get_by_role('combobox', name='Горизонт').select_option('90')
            page.get_by_role('button', name='Показать').click()
            expect(page.get_by_text('По выбранным условиям устройств нет.')).to_be_visible()
            page.get_by_role('combobox', name='Горизонт').select_option('365')
            page.get_by_role('button', name='Показать').click()
            page.get_by_role('link', name=replace.strftime('%d.%m.%Y')).click()
            page.get_by_label('Результат замены').fill('Синтетический отчёт о замене')
            page.get_by_role('button', name='Подтвердить замену').click()
            expect(page.get_by_text('Замена выполнена')).to_be_visible()
            narrow = page_for(login(app, 3), 390)
            narrow.goto(url + '/deadlines/assets')
            expect(narrow.get_by_role('link', name='Router1')).to_be_visible()
            expect(narrow.get_by_role('link', name='Router2')).to_have_count(0)
            expect(narrow.get_by_role('link', name='Планировать замену')).to_have_count(0)
            browser.close()
        print('PASS: warranty prefill, expiry horizon, replacement completion, mobile reader and organization isolation.')
    finally:
        server.shutdown()
        thread.join(timeout=3)
        fixture.close()
        patch.undo()


if __name__ == '__main__':
    main()
