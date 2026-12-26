"""Exercise the complete purchase workflow in Chromium with synthetic data."""
import os
import sys
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ.setdefault('SECRET_KEY', 'finance-browser-synthetic-only')
os.environ.setdefault('INITIAL_ADMIN_PASSWORD', 'synthetic-only')
from tests.test_internal_expenses import ledger


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    app, (writer, reader, _, _) = ledger.__wrapped__()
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

            report = url + '/expenses/?org=1&month=2026-10'
            page = page_for(writer, 1280)
            page.goto(report)
            hardware = page.get_by_role('row').filter(has=page.get_by_role('rowheader', name='Оборудование'))
            hardware.get_by_text('Изменить', exact=True).click()
            hardware.get_by_label('Лимит, ₽').fill('1000')
            hardware.get_by_label('Основание').fill('Тестовый лимит')
            hardware.get_by_role('button', name='Сохранить').click()
            expect(hardware).to_contain_text('1 000,00')
            page.get_by_role('link', name='План закупок').click()
            page.get_by_text('Новая закупка', exact=True).click()
            page.get_by_label('Что закупаем').fill('Синтетический монитор')
            page.get_by_label('Поставщик (необязательно)').fill('Тестовый поставщик')
            page.get_by_label('Категория').select_option('hardware')
            page.get_by_label('Плановая сумма, ₽').fill('1200.10')
            page.get_by_label('Обоснование').fill('Тестовая замена')
            page.get_by_role('button', name='Добавить в план').click()
            expect(page.get_by_role('heading', name='Закупка №1 · Синтетический монитор')).to_be_visible()
            path = page.url
            for action in ('Согласовать', 'Отметить заказ', 'Отметить получение'):
                details = page.locator('details').filter(has=page.get_by_text(action, exact=True))
                details.locator('summary').click()
                details.get_by_label('Основание / комментарий').fill('Тестовый документ')
                details.get_by_role('button', name='Подтвердить').click()
            page.goto(report)
            expect(page.get_by_text('Превышение 200,10')).to_be_visible()
            page.goto(path)
            details = page.locator('details').filter(has=page.get_by_text('Учесть фактический расход', exact=True))
            details.locator('summary').click()
            details.get_by_label('Сумма по документу, ₽').fill('990,50')
            details.get_by_label('Основание / комментарий').fill('Тестовый акт')
            details.get_by_role('button', name='Подтвердить').click()
            expect(page.get_by_text('Учтено в расходах', exact=True)).to_have_count(2)
            page.get_by_role('link', name='№1', exact=True).click()
            expect(page.get_by_text('Превышение 200,10')).to_have_count(0)
            expect(page.get_by_text('Закупка №1: Синтетический монитор')).to_be_visible()
            narrow = page_for(reader, 390)
            narrow.goto(report)
            expect(narrow.get_by_role('button', name='Сохранить')).to_have_count(0)
            narrow.get_by_role('link', name='План закупок').click()
            expect(narrow.get_by_text('Новая закупка', exact=True)).to_have_count(0)
            narrow.get_by_role('link', name='№1 · Синтетический монитор').click()
            expect(narrow.get_by_role('heading', name='История закупки')).to_be_visible()
            expect(narrow.get_by_role('heading', name='Следующее действие')).to_have_count(0)
            assert narrow.goto(url + '/expenses/2/purchases').status == 404
            browser.close()
        print('PASS: budget revision, procurement workflow, commitments, posting, readonly mobile access and organization isolation.')
    finally:
        server.shutdown()
        thread.join(timeout=3)


if __name__ == '__main__':
    main()
