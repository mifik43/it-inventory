"""Synthetic marketing editors and reviewer: campaign, calendar and manual placement."""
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
os.environ.setdefault('SECRET_KEY', 'marketing-browser-synthetic')
os.environ.setdefault('INITIAL_ADMIN_PASSWORD', 'synthetic-only')
from tests.test_marketing import app as marketing_fixture, login


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    with tempfile.TemporaryDirectory(prefix='marketing-browser-') as tmp:
        fixture = marketing_fixture.__wrapped__(Path(tmp))
        app = next(fixture)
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

                def page_for(user_id, width=1280, org=1):
                    context = browser.new_context(viewport={'width': width, 'height': 850}, service_workers='block')
                    context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(url + '/') else route.abort())
                    context.add_cookies([{'name': 'session', 'value': login(app, user_id, org).get_cookie('session').value,
                                          'url': url, 'httpOnly': True, 'sameSite': 'Lax'}])
                    return context.new_page()

                editor = page_for(1)
                editor.goto(url + '/social/marketing/')
                editor.get_by_role('link', name='Кампании', exact=True).click()
                editor.get_by_role('link', name='Новая кампания').click()
                editor.locator('[name=name]').fill('Seasonal campaign')
                editor.locator('[name=goal]').fill('Synthetic brief')
                editor.get_by_role('button', name='Создать кампанию').click()
                editor.get_by_role('link', name='Новый материал').click()
                expect(editor.locator('[name=campaign_id]')).to_have_value('1')
                editor.locator('[name=title]').fill('Campaign banner')
                editor.locator('[name=assignee_id]').select_option('1')
                editor.locator('[name=channel]').select_option('telegram')
                editor.locator('[name=format]').select_option('banner')
                editor.locator('[name=due_on]').fill('2026-06-15')
                editor.locator('[name=planned_at]').fill('2026-06-20T14:00')
                editor.locator('[name=body]').fill('Synthetic advertising copy')
                editor.get_by_role('button', name='Создать черновик').click()
                expect(editor.get_by_role('heading', name='Campaign banner')).to_be_visible()
                direct = editor.url
                editor.get_by_role('button', name='На согласование').click()
                expect(editor.locator('header')).to_contain_text('На согласовании')
                reviewer = page_for(2, 390)
                reviewer.goto(direct)
                expect(reviewer.get_by_role('link', name='Редактировать')).to_have_count(0)
                reviewer.get_by_role('button', name='Согласовать', exact=True).click()
                expect(reviewer.locator('header')).to_contain_text('Согласовано')
                editor.reload()
                editor.get_by_role('button', name='Запланировать размещение').click()
                expect(editor.locator('header')).to_contain_text('Запланировано')
                editor.goto(url + '/social/marketing/?view=calendar&month=2026-06')
                expect(editor.locator('.calendar-plan', has_text='Campaign banner')).to_be_visible()
                expect(editor.locator('.calendar-due', has_text='Campaign banner')).to_be_visible()
                editor.locator('.calendar-plan', has_text='Campaign banner').click()
                editor.locator('form', has=editor.locator('[name=action][value=publish]')).locator('[name=note]').fill('Actually placed')
                editor.get_by_role('button', name='Отметить опубликованным').click()
                expect(editor.locator('header')).to_contain_text('Опубликовано')
                reader = page_for(3, 390)
                reader.goto(url + '/social/marketing/?view=list')
                expect(reader.get_by_role('link', name='Новый материал')).to_have_count(0)
                expect(reader.get_by_role('link', name='Campaign banner', exact=False)).to_be_visible()
                foreign = page_for(4, org=2)
                assert foreign.goto(direct).status == 404
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
            try:
                next(fixture)
            except StopIteration:
                pass
    print('PASS: campaign, content, independent reviewer, calendar and manual placement through browser.')


if __name__ == '__main__':
    main()
