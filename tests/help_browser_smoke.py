"""Browser smoke for help search, permission-aware quick links and editing on synthetic users."""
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
os.environ.setdefault('SECRET_KEY', 'help-browser-test-only')
os.environ.setdefault('INITIAL_ADMIN_PASSWORD', 'synthetic-test-password')

from tests.test_help import help_app, login


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    with tempfile.TemporaryDirectory(prefix='it-help-browser-') as tmp:
        fixture = help_app.__wrapped__(Path(tmp))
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

                def page_for(uid, viewport):
                    client = login(app, uid)
                    context = browser.new_context(viewport=viewport, service_workers='block')
                    context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(base+'/') else route.abort())
                    context.add_cookies([{'name': 'session', 'value': client.get_cookie('session').value,
                                          'url': base, 'httpOnly': True, 'sameSite': 'Lax'}])
                    return context.new_page()

                editor = page_for(4, {'width': 1360, 'height': 900})
                reader = page_for(7, {'width': 390, 'height': 844})
                analyst = page_for(3, {'width': 390, 'height': 844})
                reader.goto(base+'/help/')
                reader.get_by_role('searchbox', name='Поиск по справке').fill('webhook')
                reader.get_by_role('button', name='Найти').click()
                reader.get_by_role('link', name='Реклама · центр публикаций и каталог площадок').click()
                expect(reader.get_by_role('link', name='Каталог площадок и профилей')).to_be_visible()
                expect(reader.get_by_role('link', name='Каналы и токены')).to_have_count(0)
                reader.get_by_role('link', name='Каталог площадок и профилей').click()
                assert reader.url.endswith('/social/publications/catalog')
                assert analyst.goto(base+'/help/section/publication').status == 404

                editor.goto(base+'/help/admin/edit/publication')
                expect(editor.get_by_role('button', name='Восстановить встроенную версию')).to_be_visible()
                editor.locator('[name=title]').fill('Ручная инструкция')
                editor.get_by_role('button', name='Добавить подраздел').click()
                editor.locator('[name="block_title[]"]').last.fill('Новый пункт')
                editor.locator('[name="block_content[]"]').last.fill('Текст безопасной инструкции')
                editor.get_by_role('button', name='Сохранить', exact=True).click()
                expect(editor.get_by_role('heading', name='Ручная инструкция')).to_be_visible()
                expect(editor.get_by_text('Текст безопасной инструкции')).to_be_visible()
                reader.goto(base+'/help/section/publication')
                expect(reader.get_by_role('heading', name='Ручная инструкция')).to_be_visible()
                expect(reader.get_by_role('link', name='Редактировать')).to_have_count(0)
                editor.get_by_role('link', name='Редактировать').click()
                editor.once('dialog', lambda dialog: dialog.accept())
                editor.get_by_role('button', name='Восстановить встроенную версию').click()
                expect(editor.get_by_role('heading', name='Реклама · центр публикаций и каталог площадок')).to_be_visible()
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
            try:
                next(fixture)
            except StopIteration:
                pass
    print('Help browser smoke passed: scoped search, catalogue link, editor, manual save and reset.')


if __name__ == '__main__':
    main()
