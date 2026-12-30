"""Normal equipment listing and selection controls in real mobile Chromium."""
import os
import re
import sys
from pathlib import Path
from threading import Thread

from jinja2 import ChoiceLoader, DictLoader
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ['MONITOR_WATCHDOG'] = 'false'

from models import Device, db
from templates.roles.permissions import Permissions
from tests.test_devices_list import device_list_app
from tests.todo_list_mobile_browser import SHELL, QuietHandler


def main():
    fixture = device_list_app.__wrapped__()
    app, permissions = next(fixture)
    try:
        # Ordinary synthetic list fixture with a manager and long inventory names.
        permissions.append(Permissions.devices_manage)
        with app.app_context():
            target = Device.query.filter_by(serial_number='SN-00').one()
            target.name = 'Синтетическое устройство 00 ' + 'ИнвентарныйИдентификатор' * 3
            target.model = 'СинтетическаяМодель' * 3
            target.serial_number = 'SYNTHETIC-LONG-' + 'ABC1234567' * 4
            target.location = 'СинтетическаяСерверная' * 3
            target.ip_address = None
            target.mac_address = None
            second = Device.query.filter_by(serial_number='SN-01').one()
            second.name = 'Синтетическое устройство 01'
            second.ip_address = None
            second.mac_address = None
            db.session.commit()
            target_id, title = target.id, target.name

        app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': SHELL}), app.jinja_loader])
        # The pre-existing in-memory SQLite fixture has a single connection.
        # Serve sequentially so parallel static requests never share a cursor.
        server = make_server('127.0.0.1', 0, app, threaded=False,
                             request_handler=QuietHandler)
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
                    context = browser.new_context(viewport={'width': width, 'height': 844},
                                                  service_workers='block')
                    context.route('**/*', lambda route: route.continue_()
                                  if route.request.url.startswith(url + '/') else route.abort())
                    page = context.new_page()
                    response = page.goto(url + '/devices')
                    assert response.status == 200
                    expect(page.get_by_role('heading', name='Список устройств')).to_be_visible()
                    page.get_by_role('searchbox', name='Поиск устройств').fill('Синтетическое устройство')
                    page.get_by_role('button', name='Применить').click()
                    expect(page.get_by_text('Найдено устройств: 2', exact=True)).to_be_visible()
                    link = page.get_by_role('link', name=title, exact=True)
                    row = link.locator('xpath=ancestor::tr')
                    if width == 390:
                        page.evaluate("document.documentElement.dataset.theme = 'dark'")
                    edit = row.get_by_role('link', name='Редактировать', exact=True)
                    expect(edit).to_have_count(1)
                    geometry = row.evaluate("""r => {
                      const box = r.getBoundingClientRect();
                      const a = Array.from(r.querySelectorAll('a')).find(e => e.textContent.trim() === 'Редактировать').getBoundingClientRect();
                      const wrapper = r.closest('.table-responsive');
                      return {pageWidth:innerWidth, documentWidth:document.documentElement.scrollWidth,
                              rowLeft:box.left, rowRight:box.right, actionLeft:a.left, actionRight:a.right,
                              actionHeight:a.height, scrollerWidth:wrapper.clientWidth,
                              scrollContent:wrapper.scrollWidth};
                    }""")
                    print(f'{width}px: {geometry}', flush=True)
                    if width < 768:
                        assert geometry['scrollContent'] <= geometry['scrollerWidth'] + 1, geometry
                        assert 0 <= geometry['actionLeft'] < geometry['actionRight'] <= width + 1, geometry
                        assert geometry['documentWidth'] <= width + 1, geometry
                        assert geometry['actionHeight'] >= 44, geometry
                        for label in ('Модель', 'Тип', 'Серийный номер', 'Местоположение',
                                      'Статус', 'Сотрудник', 'Организация'):
                            expect(row.locator('.device-field-label').get_by_text(label, exact=True)).to_be_visible()
                    else:
                        assert page.locator('.table-responsive table').evaluate(
                            "table => getComputedStyle(table).display") == 'table'
                        assert geometry['scrollContent'] <= geometry['scrollerWidth'] * 1.5, geometry
                    box = row.get_by_role('checkbox', name='Выбрать ' + title)
                    expect(box).to_have_count(1)
                    count = page.locator('[data-bulk-count]')
                    expect(count).to_have_text(re.compile(r'Выбрано: 0 / \d+'))
                    if width < 768:
                        selection = box.locator('..')
                        assert selection.evaluate("el => el.getBoundingClientRect().height") >= 44
                        selection.click()
                    else:
                        box.check()
                    expect(box).to_be_checked()
                    expect(count).to_have_text(re.compile(r'Выбрано: 1 / \d+'))
                    # Selection is only UI state; no preview/apply request is submitted.
                    page.get_by_role('button', name='Снять отметки').click()
                    expect(box).not_to_be_checked()
                    expect(count).to_have_text(re.compile(r'Выбрано: 0 / \d+'))
                    if width == 390:
                        edit.focus()
                        page.keyboard.press('Enter')
                    else:
                        edit.click()
                    expect(page.get_by_role('heading', name='Редактировать устройство')).to_be_visible()
                    expect(page.locator('input[name=name]')).to_have_value(title)
                    if width == 320:
                        page.goto(url + '/devices?q=НетТакогоСинтетическогоУстройства')
                        expect(page.get_by_text('Устройств по выбранным условиям не найдено.',
                                                exact=False)).to_be_visible()
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
                    context.close()
                browser.close()
            with app.app_context():
                target = db.session.get(Device, target_id)
                assert target.name == title and target.status == 'В использовании'
        finally:
            server.shutdown()
            thread.join(timeout=3)
    finally:
        fixture.close()
    print('PASS: existing device search, mobile rows, single selection and edit navigation.')


if __name__ == '__main__':
    main()
