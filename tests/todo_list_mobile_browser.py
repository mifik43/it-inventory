"""Task list layout in real Chromium using a disposable synthetic SQLite app."""
import os
import sys
from pathlib import Path
from threading import Thread

from jinja2 import ChoiceLoader, DictLoader
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ['MONITOR_WATCHDOG'] = 'false'

from models import Todo, db
from tests.test_todo_search import todo_app, grant_task_role
from templates.roles.permissions import Permissions


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


# The isolated fixture uses the real task route, database and templates, and
# the same local styles/content sizing as the workspace (no unrelated modules).
SHELL = '''<!doctype html><html lang="ru"><head>
<meta name="viewport" content="width=device-width, initial-scale=1">
{% for path in ('vendor/bootstrap/bootstrap.min.css',
                'vendor/bootstrap-icons/bootstrap-icons.css',
                'css/theme.css', 'css/base/base.css', 'css/utilities.css',
                'css/workspace.css') %}
<link rel="stylesheet" href="{{ url_for('static', filename=path) }}">
{% endfor %}{% block styles %}{% endblock %}
</head><body class="inventory-app"><div class="container-fluid app-shell"><div class="row">
<aside class="col-md-3 col-lg-2 sidebar-col"></aside>
<div class="main-content p-0 content-col col-md-9 col-lg-10">
<main class="container-fluid app-page py-4">{% block content %}{% endblock %}</main>
</div></div></div></body></html>'''


def main():
    fixture = todo_app.__wrapped__()
    app, client = next(fixture)
    try:
        # Distinct but ordinary synthetic tasks, with a long real-world title.
        grant_task_role(app, Permissions.todo_manage)
        with app.app_context():
            task = Todo.query.first()
            task.title = 'Заменить маршрутизатор ' + 'СинтетическийИнвентарныйНомер' * 3
            db.session.commit()
            task_id = task.id
        app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': SHELL}), app.jinja_loader])
        server = make_server('127.0.0.1', 0, app, threaded=True,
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
                    context.add_cookies([{'name': 'session', 'value': client.get_cookie('session').value,
                                          'url': url, 'httpOnly': True, 'sameSite': 'Lax'}])
                    page = context.new_page()
                    response = page.goto(url + '/todo?q=маршрутизатор&show_completed=true')
                    assert response.status == 200
                    expect(page.get_by_role('heading', name='Задачи IT-отдела')).to_be_visible()
                    link = page.locator(f'a[href^="/todo/{task_id}?"]:not(.badge)')
                    expect(link).to_have_count(1)
                    row = link.locator('xpath=ancestor::tr')
                    if width == 390:
                        page.evaluate("document.documentElement.dataset.theme = 'dark'")
                    expect(row.get_by_text('новая' if width == 320 else 'в работе', exact=True)).to_be_visible()
                    expect(row.get_by_role('cell', name='Отдел эксплуатации', exact=True)).to_be_visible()
                    edit = row.locator(f'a[href="/edit_todo/{task_id}"]')
                    expect(edit).to_have_count(1)
                    geometry = row.evaluate("""r => {
                      const box = r.getBoundingClientRect();
                      const a = r.querySelector('a[title="Редактировать"]').getBoundingClientRect();
                      const wrapper = r.closest('.table-responsive');
                      return {pageWidth:innerWidth, documentWidth:document.documentElement.scrollWidth,
                              rowLeft:box.left, rowRight:box.right, actionLeft:a.left, actionRight:a.right,
                              actionWidth:a.width, actionHeight:a.height, scrollerWidth:wrapper.clientWidth,
                              scrollContent:wrapper.scrollWidth};
                    }""")
                    print(f'{width}px: {geometry}', flush=True)
                    if width < 768:
                        assert geometry['scrollContent'] <= geometry['scrollerWidth'] + 1, geometry
                        assert 0 <= geometry['actionLeft'] < geometry['actionRight'] <= width + 1, geometry
                        assert geometry['documentWidth'] <= width + 1, geometry
                        assert geometry['actionWidth'] >= 44 and geometry['actionHeight'] >= 44, geometry
                        for label in ('Статус', 'Приоритет', 'Организация', 'Начало задачи',
                                      'Срок выполнения', 'Дата создания'):
                            expect(row.get_by_text(label, exact=True)).to_be_visible()
                    if width == 320:
                        # Confirm both existing normal actions remain reachable and
                        # return to the same filtered list, on synthetic data only.
                        row.get_by_role('button', name='Отметить как выполненную').click()
                        expect(page.locator('input[name=q]')).to_have_value('маршрутизатор')
                        expect(row.get_by_text('выполнена', exact=True)).to_be_visible()
                        row.get_by_role('button', name='Вернуть в работу').click()
                        expect(row.get_by_text('в работе', exact=True)).to_be_visible()
                    if width >= 768:
                        assert page.locator('.table-responsive table').evaluate(
                            "table => getComputedStyle(table).display") == 'table'
                    if width == 390:
                        edit.focus()
                        page.keyboard.press('Enter')
                    else:
                        edit.click()
                    expect(page.get_by_role('heading', name='Редактировать задачу')).to_be_visible()
                    context.close()
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=3)
    finally:
        fixture.close()
    print('PASS: existing task listing and edit navigation fit 320/390px and retain desktop table.')


if __name__ == '__main__':
    main()
