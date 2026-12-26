"""Synthetic file upload, pinned version and manual performance reporting in Chromium."""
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
os.environ.setdefault('SECRET_KEY', 'creative-browser-synthetic')
os.environ.setdefault('INITIAL_ADMIN_PASSWORD', 'synthetic-only')
from tests.test_marketing import app as marketing_fixture, login
from tests.test_marketing_creatives import png


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    with tempfile.TemporaryDirectory(prefix='creative-browser-') as tmp:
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

                def page_for(user_id, width=1280):
                    context = browser.new_context(viewport={'width': width, 'height': 850}, service_workers='block')
                    context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(url + '/') else route.abort())
                    context.add_cookies([{'name':'session','value':login(app,user_id).get_cookie('session').value,
                                          'url':url,'httpOnly':True,'sameSite':'Lax'}])
                    return context.new_page()

                editor = page_for(1)
                editor.goto(url+'/social/media/new')
                editor.locator('[name=title]').fill('Seasonal design')
                editor.locator('[name=category]').select_option('banner')
                editor.locator('[name=file]').set_input_files({'name':'banner.png','mimeType':'image/png','buffer':png('red')})
                editor.get_by_role('button',name='Загрузить файл').click()
                expect(editor.get_by_role('heading',name='Seasonal design')).to_be_visible()
                asset_url=editor.url
                editor.goto(url+'/social/marketing/new')
                editor.locator('[name=title]').fill('Seasonal content')
                editor.locator('[name=channel]').select_option('vk')
                editor.locator('[name=body]').fill('Synthetic content')
                editor.get_by_role('button',name='Создать черновик').click()
                direct=editor.url
                editor.get_by_role('link',name='Прикрепить из медиатеки').click()
                editor.locator('.media-tile',has_text='Seasonal design').click()
                editor.get_by_role('button',name='Закрепить эту версию').click()
                expect(editor.locator('.media-linked')).to_contain_text('Версия 1')
                editor.get_by_role('button',name='На согласование').click()
                reviewer=page_for(2,390)
                reviewer.goto(direct)
                expect(reviewer.locator('.media-linked')).to_contain_text('Версия 1')
                reviewer.get_by_role('button',name='Согласовать',exact=True).click()
                editor.goto(asset_url)
                editor.locator('[name=file]').set_input_files({'name':'banner-v2.png','mimeType':'image/png','buffer':png('blue')})
                editor.get_by_role('button',name='Загрузить версию').click()
                expect(editor.get_by_text('Текущая версия 2',exact=True)).to_be_visible()
                editor.goto(direct)
                expect(editor.locator('.media-linked')).to_contain_text('Версия 1')
                expect(editor.get_by_role('link',name='Прикрепить из медиатеки')).to_have_count(0)
                editor.locator('form',has=editor.locator('[name=action][value=publish]')).locator('[name=note]').fill('Synthetic placement')
                editor.get_by_role('button',name='Отметить опубликованным').click()
                expect(editor.locator('header')).to_contain_text('Опубликовано')
                writer=page_for(11,390)
                writer.goto(url+'/social/analytics/content/1')
                writer.locator('[name=views]').fill('1000')
                writer.locator('[name=clicks]').fill('100')
                writer.locator('[name=leads]').fill('10')
                writer.locator('[name=spend_kopecks]').fill('250')
                writer.get_by_role('button',name='Сохранить замер').click()
                expect(writer.get_by_role('heading',name='История замеров')).to_be_visible()
                analyst=page_for(10,390)
                analyst.goto(url+'/social/analytics/')
                expect(analyst.locator('.marketing-metrics')).to_contain_text('10,00%')
                expect(analyst.locator('.marketing-metrics')).to_contain_text('25,00 ₽')
                expect(analyst.get_by_role('link',name='Скачать CSV')).to_be_visible()
                analyst.get_by_role('link',name='Seasonal content').click()
                expect(analyst.get_by_role('button',name='Сохранить замер')).to_have_count(0)
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
            try:
                next(fixture)
            except StopIteration:
                pass
    print('PASS: protected creative upload, approval pinned to previous version and cumulative analytics in browser.')


if __name__ == '__main__':
    main()
