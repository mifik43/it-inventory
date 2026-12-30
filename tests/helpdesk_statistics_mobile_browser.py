"""Synthetic ordinary HelpDesk report layout in real Chromium."""
import os
import sys
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from threading import Thread

from jinja2 import ChoiceLoader, DictLoader
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ['MONITOR_WATCHDOG'] = 'false'

from models import Organization, db
from tests.test_helpdesk import app as helpdesk_fixture, login
from tests.test_helpdesk_statistics import seed
from tests.todo_list_mobile_browser import SHELL, QuietHandler


def main():
    with tempfile.TemporaryDirectory(prefix='it-helpdesk-stats-mobile-') as tmp:
        fixture = helpdesk_fixture.__wrapped__(Path(tmp))
        app = next(fixture)
        org_title = 'Синтетическая организация ' + 'НазваниеПодразделения' * 3
        with app.app_context():
            db.session.get(Organization, 1).name = org_title
            now = datetime.now(UTC).replace(tzinfo=None)
            seed(1, now, days=2, status='resolved', response=30, resolution=120, assignee=2)
            seed(1, now, days=12, status='new', assignee=2)
            db.session.commit()
        app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': SHELL}), app.jinja_loader])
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
                    ctx.add_cookies([{'name': 'session', 'value': login(app, 2).get_cookie('session').value,
                                      'url': url, 'httpOnly': True, 'sameSite': 'Lax'}])
                    page = ctx.new_page()
                    page.goto(url + '/helpdesk/')
                    page.get_by_role('link', name='Статистика').click()
                    expect(page.get_by_role('heading', name='Статистика HelpDesk')).to_be_visible()
                    page.get_by_role('link', name='7 дней', exact=True).click()
                    expect(page.locator('[aria-current=page]')).to_have_text('7 дней')
                    expect(page.get_by_text('100%', exact=True)).to_have_count(2)
                    groups = page.locator('section.card').filter(has=page.get_by_role('heading', name='По организациям', exact=True))
                    row = groups.get_by_role('row').filter(has_text=org_title)
                    expect(row).to_have_count(1)
                    columns = ('Поступило', 'Решены/закрыты', 'Открыты сейчас', 'Просрочен ответ', 'Просрочено решение', 'Работа, мин')
                    for group in (groups, page.locator('section.card').filter(has=page.get_by_role('heading', name='По текущему назначению', exact=True))):
                        table = group.get_by_role('table')
                        data_row = table.get_by_role('row').nth(1)
                        expect(data_row.get_by_role('cell')).to_have_count(6)
                        for n, value in enumerate(('1', '1', '1', '1', '1', '30')):
                            cell = data_row.get_by_role('cell').nth(n)
                            assert cell.evaluate("e => [...e.childNodes].filter(n=>n.nodeType===3).map(n=>n.textContent).join('').trim()") == value
                            if width < 768:
                                expect(cell.locator('.desk-summary-label')).to_have_text(columns[n])
                                expect(cell.locator('.desk-summary-label')).to_be_visible()
                            else:
                                expect(table.get_by_role('columnheader', name=columns[n], exact=True)).to_be_visible()
                                expect(cell.locator('.desk-summary-label')).to_be_hidden()
                    geometry = row.evaluate("""r=>{const box=r.getBoundingClientRect(), last=r.lastElementChild.getBoundingClientRect(), sc=r.closest('.table-responsive'); return {rowRight:box.right,lastRight:last.right,scroller:sc.clientWidth,content:sc.scrollWidth,doc:document.documentElement.scrollWidth}}""")
                    print(f'{width}px: {geometry}', flush=True)
                    if width < 768:
                        assert geometry['content'] <= geometry['scroller']+1, geometry
                        assert geometry['lastRight'] <= width+1, geometry
                    assert geometry['doc'] <= width+1, geometry
                    if width == 1280:
                        assert groups.get_by_role('table').evaluate("t=>getComputedStyle(t).display") == 'table'
                        assert geometry['content'] <= geometry['scroller']+1, geometry
                    if width == 390:
                        page.evaluate("document.documentElement.dataset.theme = 'dark'")
                    page.get_by_role('link', name='30 дней', exact=True).click()
                    expect(page.locator('[aria-current=page]')).to_have_text('30 дней')
                    expect(page.get_by_text('50%', exact=True)).to_have_count(2)
                    updated = groups.get_by_role('row').filter(has_text=org_title)
                    for n, value in enumerate(('2', '1', '1', '1', '1', '60')):
                        assert updated.get_by_role('cell').nth(n).evaluate("e => [...e.childNodes].filter(n=>n.nodeType===3).map(n=>n.textContent).join('').trim()") == value
                    ctx.close()
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=3)
            fixture.close()
    print('PASS: HelpDesk grouped metrics visible and correctly labelled across mobile/desktop with unchanged period totals.')


if __name__ == '__main__':
    main()
