"""Ordinary employee equipment list filters in a disposable synthetic warehouse."""
import os
import sys
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlsplit

from jinja2 import ChoiceLoader, DictLoader
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ['MONITOR_WATCHDOG'] = 'false'

from models import Device, StockMovement, db
from tests.test_warehouse import app as warehouse_fixture, login, move
from tests.todo_list_mobile_browser import SHELL, QuietHandler


def main():
    fixture = warehouse_fixture.__wrapped__()
    app = next(fixture)
    try:
        app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': SHELL}), app.jinja_loader])
        client = login(app)
        asset = '/warehouse/devices/1'
        assert move(client, asset, 0, 'receive').status_code == 302
        assert move(client, asset, 1, 'issue', employee_id=2, location='Synthetic desk').status_code == 302
        with app.app_context():
            target = db.session.get(Device, 1)
            target.name = 'Синтетический ноутбук ' + 'Идентификатор' * 3
            title = target.name
            db.session.commit()
            count_before = StockMovement.query.count()
        server = make_server('127.0.0.1', 0, app, threaded=False, request_handler=QuietHandler)
        url = f'http://127.0.0.1:{server.server_port}'
        app.config['PUBLIC_ORIGIN'] = url
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with sync_playwright() as pw:
                args = {'headless': True, 'args': ['--no-sandbox', '--disable-dev-shm-usage']}
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                    args['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser = pw.chromium.launch(**args)
                for width in (320, 390, 1280):
                    ctx = browser.new_context(viewport={'width': width, 'height': 844}, service_workers='block')
                    ctx.route('**/*', lambda route: route.continue_() if route.request.url.startswith(url + '/') else route.abort())
                    ctx.add_cookies([{'name': 'session', 'value': login(app).get_cookie('session').value,
                                      'url': url, 'httpOnly': True, 'sameSite': 'Lax'}])
                    page = ctx.new_page()
                    page.goto(url + asset)
                    page.get_by_role('link', name='Вся техника сотрудника →').click()
                    expect(page.get_by_role('heading', name='Выдано сотруднику · Employee 2 (user2)')).to_be_visible()
                    expect(page.locator('.stock-row')).to_have_count(1)
                    search = page.get_by_role('searchbox', name='Поиск по складу')
                    search.fill('НетТакогоСинтетическогоУстройства')
                    page.get_by_role('combobox', name='Фильтр склада').select_option(label='На складе')
                    search.press('Enter')
                    expect(page.get_by_text('По выбранным условиям ничего не найдено.')).to_be_visible()
                    assert parse_qs(urlsplit(page.url).query)['employee_id'] == ['2']
                    reset = page.get_by_role('link', name='Сбросить', exact=True)
                    if width == 390:
                        page.evaluate("document.documentElement.dataset.theme = 'dark'")
                    if width < 768:
                        assert reset.bounding_box()['height'] >= 44
                    if width == 390:
                        reset.focus()
                        page.keyboard.press('Enter')
                    else:
                        reset.click()
                    expect(page.get_by_role('searchbox', name='Поиск по складу')).to_have_value('')
                    args = parse_qs(urlsplit(page.url).query)
                    print(f'{width}px reset: {args}, rows={page.locator(".stock-row").count()}', flush=True)
                    assert args.get('employee_id') == ['2'], args
                    assert not args.get('q') and not args.get('status')
                    expect(page.get_by_role('heading', name='Выдано сотруднику · Employee 2 (user2)')).to_be_visible()
                    expect(page.locator('.stock-row')).to_have_count(1)
                    expect(page.locator('.stock-row').get_by_text(title, exact=True)).to_be_visible()
                    expect(page.get_by_role('searchbox', name='Поиск по складу')).to_have_value('')
                    expect(page.get_by_role('combobox', name='Фильтр склада')).to_have_value('')
                    exit_scope = page.get_by_role('link', name='Вся техника склада', exact=True)
                    if width < 768:
                        assert exit_scope.bounding_box()['height'] >= 44
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth+1')
                    exit_scope.click()
                    assert not parse_qs(urlsplit(page.url).query).get('employee_id')
                    expect(page.locator('.stock-row')).to_have_count(2)
                    expect(page.get_by_role('heading', name='Выдано сотруднику', exact=False)).to_have_count(0)
                    page.get_by_role('searchbox', name='Поиск по складу').fill('НетТакогоСинтетическогоУстройства')
                    page.get_by_role('button', name='Найти').click()
                    page.get_by_role('link', name='Сбросить', exact=True).click()
                    assert not parse_qs(urlsplit(page.url).query).get('employee_id')
                    expect(page.locator('.stock-row')).to_have_count(2)
                    ctx.close()
                browser.close()
            with app.app_context():
                assert StockMovement.query.count() == count_before
        finally:
            server.shutdown()
            thread.join(timeout=3)
    finally:
        fixture.close()
    print("PASS: selected employee stays selected while clearing search/status, with explicit return to all equipment and unchanged warehouse records.")


if __name__ == '__main__':
    main()
