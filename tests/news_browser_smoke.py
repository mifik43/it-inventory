"""Real-browser form/visibility regression for the news portal with synthetic SQLite fixtures."""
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
os.environ.setdefault('SECRET_KEY', 'news-browser-synthetic-only')
os.environ.setdefault('INITIAL_ADMIN_PASSWORD', 'synthetic-test-password')

from tests.test_news import app as fixture_app, login


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    with tempfile.TemporaryDirectory(prefix='it-news-browser-') as tmp:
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

                editor = page_for(2, 1)
                employee = page_for(1, 1, mobile=True)
                outsider = page_for(3, 2, mobile=True)
                broadcaster = page_for(5, 1)

                editor.goto(base+'/news/')
                editor.get_by_role('link', name='Создать новость').click()
                editor.locator('[name=audience]').select_option('1')
                editor.locator('[name=title]').fill('Office update')
                editor.locator('[name=body]').fill('First line\n<svg onload=alert(1)>')
                editor.get_by_role('button', name='Сохранить черновик').click()
                expect(editor.get_by_text('Черновик · не виден читателям')).to_be_visible()
                private_url = editor.url
                assert employee.goto(private_url).status == 404

                editor.get_by_role('link', name='Редактировать').click()
                editor.locator('#news-pin').check()
                editor.get_by_role('button', name='Опубликовать', exact=True).click()
                expect(editor.get_by_text('Закреплено')).to_be_visible()
                employee.goto(base+'/news/')
                expect(employee.get_by_role('link', name='Office update')).to_be_visible()
                employee.get_by_role('link', name='Office update').click()
                expect(employee.get_by_text('<svg onload=alert(1)>', exact=False)).to_be_visible()
                assert employee.locator('svg[onload]').count() == 0
                assert outsider.goto(private_url).status == 404

                broadcaster.goto(base+'/news/new')
                broadcaster.locator('[name=audience]').select_option('global')
                broadcaster.locator('[name=title]').fill('Company event')
                broadcaster.locator('[name=body]').fill('All offices welcome.')
                broadcaster.get_by_role('button', name='Опубликовать').click()
                for page in (employee, outsider):
                    page.goto(base+'/news/')
                    page.get_by_role('link', name='Общие новости', exact=True).click()
                    expect(page.get_by_role('link', name='Company event')).to_be_visible()
                    expect(page.get_by_role('link', name='Office update')).to_have_count(0)
                    page.get_by_role('link', name='Новости организации', exact=True).click()
                    expect(page.get_by_role('link', name='Company event')).to_have_count(0)
                expect(employee.get_by_role('link', name='Office update')).to_be_visible()
                expect(outsider.get_by_role('link', name='Office update')).to_have_count(0)

                editor.goto(private_url)
                editor.get_by_role('link', name='Редактировать').click()
                editor.get_by_role('button', name='Снять с публикации').click()
                expect(editor.get_by_text('Черновик · не виден читателям')).to_be_visible()
                assert employee.goto(private_url).status == 404
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
            try:
                next(fixture)
            except StopIteration:
                pass
    print('News browser smoke passed: publishing, drafts, pin, global feed and org isolation.')


if __name__ == '__main__':
    main()
