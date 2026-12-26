"""Chromium smoke: purchase -> stock receipt -> asset origin, using synthetic data."""
import os
import sys
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ.setdefault('SECRET_KEY', 'receipt-browser-synthetic-only')
os.environ.setdefault('INITIAL_ADMIN_PASSWORD', 'synthetic-only')
from tests.test_purchase_receipts import purchase_fixture
from tests.test_warehouse import app as warehouse_fixture, login


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    fixture = warehouse_fixture.__wrapped__()
    app = purchase_fixture.__wrapped__(next(fixture))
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

            def page_for(user_id, width):
                context = browser.new_context(viewport={'width': width, 'height': 850}, service_workers='block')
                context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(url + '/') else route.abort())
                context.add_cookies([{'name': 'session', 'value': login(app, user_id).get_cookie('session').value,
                                      'url': url, 'httpOnly': True, 'sameSite': 'Lax'}])
                return context.new_page()

            purchase = url + '/expenses/1/purchases/1'
            page = page_for(1, 1280)
            page.goto(purchase)
            page.get_by_role('link', name='Новая техника').click()
            page.get_by_label('Название', exact=True).fill('Browser synthetic server')
            page.get_by_label('Тип устройства').fill('Server')
            page.get_by_label('Модель').fill('Synthetic')
            page.get_by_label('Серийный номер').fill('BROWSER-RECEIPT-01')
            page.get_by_label('Место хранения').fill('Rack A')
            page.get_by_label('Комментарий или номер документа').fill('Тестовый документ')
            page.get_by_role('button', name='Принять на склад').click()
            expect(page.get_by_role('heading', name='Приёмка на склад · 1')).to_be_visible()
            page.get_by_role('link', name='Browser synthetic server').click()
            expect(page.get_by_role('link', name='Закупка №1 · Purchase 1').first).to_be_visible()
            page.get_by_role('link', name='Карточка устройства →').click()
            expect(page.get_by_role('link', name='Закупка №1 · Purchase 1')).to_be_visible()
            page.get_by_role('link', name='Закупка №1 · Purchase 1').click()
            page.get_by_role('link', name='Пополнение остатка').click()
            page.get_by_label('Расходник', exact=True).select_option('1')
            page.get_by_label('Количество поступило (в единицах позиции)').fill('3')
            page.get_by_role('button', name='Принять на склад').click()
            expect(page.get_by_role('heading', name='Приёмка на склад · 2')).to_be_visible()
            expect(page.get_by_text('Текущий остаток: 8 pcs')).to_be_visible()
            expect(page.get_by_text('Заказано', exact=True)).to_be_visible()
            narrow = page_for(8, 390)
            narrow.goto(purchase)
            expect(narrow.get_by_role('heading', name='Приёмка на склад · 2')).to_be_visible()
            expect(narrow.get_by_role('link', name='Новая техника')).to_have_count(0)
            expect(narrow.get_by_role('link', name='Пополнение остатка')).to_have_count(0)
            limited = page_for(6, 390)
            limited.goto(purchase)
            expect(limited.get_by_role('heading', name='Приёмка на склад · 1')).to_be_visible()
            expect(limited.get_by_role('link', name='Browser synthetic server')).to_have_count(0)
            assert limited.goto(url+'/expenses/1/purchases/1/receipt/device').status == 403
            browser.close()
        print('PASS: new device receipt, stock replenishment, origin links, purchase status, mobile and source-based permissions.')
    finally:
        server.shutdown()
        thread.join(timeout=3)
        fixture.close()


if __name__ == '__main__':
    main()
