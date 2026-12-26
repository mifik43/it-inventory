"""Synthetic account, approval, explicit queued send, copy and discussion in the browser."""
import os
import sys
import tempfile
from pathlib import Path
from threading import Thread

from cryptography.fernet import Fernet
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ.setdefault('SECRET_KEY', 'publication-browser-synthetic')
os.environ.setdefault('INITIAL_ADMIN_PASSWORD', 'synthetic-only')
os.environ['MARKETING_PUBLISH_ENABLED'] = '1'
os.environ['MARKETING_PUBLISH_KEY'] = Fernet.generate_key().decode()

from templates.marketing.publication_service import run_one
from templates.marketing.publish_adapters import Delivery
from tests.test_marketing import app as marketing_fixture, login


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    with tempfile.TemporaryDirectory(prefix='publication-browser-') as tmp:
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
                    context.add_cookies([{'name': 'session', 'value': login(app, user_id).get_cookie('session').value,
                                          'url': url, 'httpOnly': True, 'sameSite': 'Lax'}])
                    return context.new_page()

                account = page_for(9)
                account.goto(url + '/social/publications/accounts/new')
                account.locator('[name=name]').fill('Synthetic MAX channel')
                account.locator('[name=channel]').select_option('max')
                account.locator('[name=target]').fill('-987')
                account.locator('[name=token]').fill('synthetic-max-token')
                account.get_by_role('button', name='Добавить', exact=True).click()
                expect(account.get_by_role('heading', name='Synthetic MAX channel')).to_be_visible()
                expect(account.locator('body')).not_to_contain_text('synthetic-max-token')

                # Real entry point: selectable catalog, search/filter, manual mode never asks for a secret.
                account.get_by_role('link', name='Добавить платформу / документация').click()
                expect(account.get_by_role('heading', name='Добавить социальную платформу')).to_be_visible()
                account.locator('#platform-search').fill('Instagram')
                expect(account.get_by_role('heading', name='Instagram', exact=True)).to_be_visible()
                expect(account.get_by_role('heading', name='MAX', exact=True)).not_to_be_visible()
                card = account.get_by_role('article').filter(has=account.get_by_role('heading', name='Instagram', exact=True))
                card.get_by_role('link', name='Добавить профиль').click()
                expect(account.locator('[name=mode]')).to_have_value('manual')
                expect(account.locator('[name=token]')).to_be_disabled()
                account.locator('[name=name]').fill('Synthetic brand profile')
                account.locator('[name=target]').fill('brand-test')
                account.locator('[name=public_url]').fill('https://www.instagram.com/brand-test/')
                account.get_by_role('button', name='Добавить', exact=True).click()
                expect(account.get_by_role('heading', name='Synthetic brand profile')).to_be_visible()
                account.goto(url+'/social/publications/accounts/new?channel=discord&mode=auto')
                expect(account.locator('#platform-token-label')).to_contain_text('URL входящего вебхука')
                expect(account.locator('#platform-target-label')).to_contain_text('ID текстового канала')
                account.locator('[name=channel]').select_option('vk')
                expect(account.locator('#platform-token-label')).to_contain_text('Пользовательский access token')
                account.locator('[name=channel]').select_option('youtube')
                expect(account.locator('[name=mode]')).to_have_value('manual')
                expect(account.locator('[name=token]')).to_be_disabled()

                editor = page_for(1)
                editor.goto(url + '/social/marketing/new')
                editor.locator('[name=title]').fill('Synthetic MAX post')
                editor.locator('[name=channel]').select_option('max')
                editor.locator('[name=format]').select_option('post')
                editor.locator('[name=body]').fill('Message for test only')
                editor.get_by_role('button', name='Создать черновик').click()
                detail = editor.url
                editor.get_by_role('button', name='На согласование').click()
                reviewer = page_for(2)
                reviewer.goto(detail)
                reviewer.get_by_role('button', name='Согласовать', exact=True).click()
                publisher = page_for(8, 390)
                publisher.goto(detail)
                publisher.get_by_role('link', name='Подготовить автопубликацию').click()
                publisher.locator('[name=account_id]').select_option('1')
                publisher.locator('[name=confirmed]').check()
                publisher.get_by_role('button', name='Подтвердить и поставить в очередь').click()
                expect(publisher.get_by_role('article').get_by_text('В очереди', exact=True)).to_be_visible()
                with app.app_context():
                    assert run_one(lambda *_: Delivery('succeeded', provider_id='synthetic-mid'))
                    assert not run_one(lambda *_: (_ for _ in ()).throw(AssertionError('duplicate send')))
                publisher.reload()
                expect(publisher.get_by_role('article').get_by_text('Опубликовано', exact=True)).to_be_visible()
                editor.goto(detail)
                expect(editor.locator('header')).to_contain_text('Опубликовано')
                editor.locator('form', has=editor.locator('textarea[name=note][placeholder]')).locator('textarea').fill('Review for another channel')
                editor.get_by_role('button', name='Добавить комментарий').click()
                expect(editor.get_by_text('Review for another channel')).to_be_visible()
                editor.get_by_text('Создать копию под другой канал', exact=True).click()
                editor.locator('[name=channel]').select_option('youtube')
                editor.locator('[name=format]').select_option('video')
                editor.get_by_role('button', name='Создать копию').click()
                expect(editor.locator('header')).to_contain_text('Черновик')
                expect(editor.locator('header')).to_contain_text('YouTube')
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=5)
            try:
                next(fixture)
            except StopIteration:
                pass
    print('PASS: encrypted MAX channel, explicit queue, synthetic result, discussion and copy to YouTube.')


if __name__ == '__main__':
    main()
