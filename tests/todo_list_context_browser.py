"""Normal task navigation must retain a filtered, paginated list context."""
import os
import sys
from datetime import date, datetime
from pathlib import Path
from threading import Thread
from urllib.parse import parse_qs, urlencode, urlsplit

from jinja2 import ChoiceLoader, DictLoader
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ['MONITOR_WATCHDOG'] = 'false'

from models import Todo, TodoComment, db
from templates.roles.permissions import Permissions
from tests.test_todo_search import todo_app, grant_task_role
from tests.todo_list_mobile_browser import SHELL, QuietHandler

LIST_PARAMS = {
    'q': 'Контекст фильтра',
    'status': 'новая',
    'priority': 'средний',
    'deadline': 'overdue',
    'show_completed': 'false',
    'per_page': '25',
    'page': '2',
}


def assert_list_url(url):
    parsed = urlsplit(url)
    assert parsed.path == '/todo'
    actual = {key: values[0] for key, values in parse_qs(parsed.query).items()}
    assert actual == LIST_PARAMS, (actual, LIST_PARAMS)


def main():
    fixture = todo_app.__wrapped__()
    app, client = next(fixture)
    try:
        grant_task_role(app, Permissions.todo_manage)
        with app.app_context():
            tasks = [
                Todo(title=f'Контекст фильтра задача {i:02}', organization_id=1,
                     status='новая', priority='средний', due_date=date(2020, 1, 1),
                     created_at=datetime(2020, 1, 1, 0, 0, i))
                for i in range(31)
            ]
            db.session.add_all(tasks)
            db.session.flush()
            target = tasks[0]
            target_id, title = target.id, target.title
            db.session.add_all([
                TodoComment(todo_id=target_id, author_id=1, body=f'Обычный комментарий {i:02}')
                for i in range(28)
            ])
            db.session.commit()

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
                for width in (390, 1280):
                    context = browser.new_context(viewport={'width': width, 'height': 844},
                                                  service_workers='block')
                    context.route('**/*', lambda route: route.continue_()
                                  if route.request.url.startswith(url + '/') else route.abort())
                    context.add_cookies([{'name': 'session', 'value': client.get_cookie('session').value,
                                          'url': url, 'httpOnly': True, 'sameSite': 'Lax'}])
                    page = context.new_page()
                    response = page.goto(url + '/todo?' + urlencode(LIST_PARAMS))
                    assert response.status == 200
                    expect(page.get_by_text('Задачи: 26–31 из 31 · Страница 2 из 2')).to_be_visible()
                    task_link = page.get_by_role('link', name=title, exact=True)
                    if width == 1280:
                        task_link.locator('xpath=ancestor::tr').locator('a.badge[href$="#comments"]').click()
                    else:
                        task_link.click()
                    expect(page.get_by_role('heading', name=title, exact=True)).to_be_visible()
                    back = page.get_by_role('link', name='← К списку задач')
                    href = back.get_attribute('href')
                    print(f'{width}px initial detail back href: {href}', flush=True)
                    assert_list_url(href)
                    expect(page.get_by_text('Обычный комментарий 27', exact=True)).to_be_visible()
                    page.locator('#comments').get_by_role('link', name='Дальше', exact=True).click()
                    expect(page.get_by_text('Обычный комментарий 00', exact=True)).to_be_visible()
                    assert_list_url(back.get_attribute('href'))
                    if width == 390:
                        page.get_by_label('Добавить комментарий').fill('Новый обычный комментарий')
                        page.get_by_role('button', name='Отправить').click()
                        expect(page.get_by_text('Новый обычный комментарий', exact=True)).to_be_visible()
                        assert_list_url(back.get_attribute('href'))
                    back.click()
                    assert_list_url(page.url)
                    expect(page.get_by_role('link', name=title, exact=True)).to_be_visible()
                    expect(page.get_by_text('Задачи: 26–31 из 31 · Страница 2 из 2')).to_be_visible()
                    if width == 1280:
                        page.get_by_role('link', name=title, exact=True).click()
                        page.get_by_role('button', name='Отметить выполненной').click()
                        assert_list_url(page.url)
                        expect(page.get_by_role('link', name=title, exact=True)).to_have_count(0)
                        expect(page.get_by_text('Задачи: 26–30 из 30 · Страница 2 из 2')).to_be_visible()
                    context.close()
                browser.close()
        finally:
            server.shutdown()
            thread.join(timeout=3)
    finally:
        fixture.close()
    print('PASS: list query, deadline, status, priority, size and page preserved through task, comment pages, reply and completion.')


if __name__ == '__main__':
    main()
