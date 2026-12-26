"""Synthetic multi-admin, multi-dialog browser regression including live polling."""
import os
import sys
import tempfile
from pathlib import Path
from threading import Thread

from jinja2 import ChoiceLoader, DictLoader
from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ.setdefault('SECRET_KEY', 'support-chat-browser-synthetic-only')
os.environ.setdefault('INITIAL_ADMIN_PASSWORD', 'synthetic-only')
from tests.test_helpdesk import app as helpdesk_fixture, login


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    with tempfile.TemporaryDirectory(prefix='support-chat-browser-') as tmp:
        fixture = helpdesk_fixture.__wrapped__(Path(tmp))
        app = next(fixture)
        # Preserve the script/style blocks of the real shell while isolating unrelated modules.
        app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '<html><head>{% block styles %}{% endblock %}</head><body>{% block content %}{% endblock %}{% block scripts %}{% endblock %}</body></html>'}), app.jinja_loader])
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

                def submit(page, title, *, requester=None):
                    page.get_by_role('link', name='Новая заявка').click()
                    if requester:
                        page.locator('#requester_id').select_option(str(requester))
                    page.locator('#title').fill(title)
                    page.locator('#description').fill('Синтетическое описание')
                    page.get_by_role('button', name='Создать и открыть чат').click()
                    expect(page.get_by_role('heading', name=f'№{1 if title == "First issue" else 2 if title == "Second issue" else 3} · {title}')).to_be_visible()

                owner = page_for(1, 390)
                owner.goto(url + '/helpdesk/chats')
                submit(owner, 'First issue')
                submit(owner, 'Second issue')
                with owner.expect_popup() as popup:
                    owner.get_by_role('link', name='Диалог №1 в новой вкладке').click()
                first = popup.value
                expect(first.get_by_role('heading', name='№1 · First issue')).to_be_visible()
                expect(owner.get_by_role('heading', name='№2 · Second issue')).to_be_visible()
                first.locator('#support-comment').fill('Draft for first')
                owner.locator('#support-comment').fill('Draft for second')
                staff = page_for(2)
                colleague = page_for(7)
                for page in [staff, colleague]:
                    page.goto(url + '/helpdesk/chats/1')
                    expect(page.get_by_role('button', name='Принять в работу')).to_be_visible()
                staff.get_by_role('button', name='Принять в работу').click()
                colleague.bring_to_front()
                expect(colleague.get_by_role('button', name='Принять в работу')).to_be_hidden(timeout=12000)
                expect(colleague.locator('#support-status')).to_contain_text('user2', timeout=12000)
                first.bring_to_front()
                expect(first.locator('#support-status')).to_contain_text('user2', timeout=12000)
                expect(first.locator('#support-comment')).to_have_value('Draft for first')
                expect(owner.locator('#support-comment')).to_have_value('Draft for second')
                colleague.goto(url + '/helpdesk/chats/2')
                colleague.get_by_role('button', name='Принять в работу').click()
                staff.locator('#support-comment').fill('Please check the cable')
                staff.get_by_role('button', name='Отправить').click()
                first.bring_to_front()
                expect(first.locator('#support-messages')).to_contain_text('Please check the cable', timeout=12000)
                first.get_by_role('button', name='Отправить').click()
                staff.bring_to_front()
                expect(staff.locator('#support-messages')).to_contain_text('Draft for first', timeout=12000)
                expect(colleague.locator('#support-messages')).not_to_contain_text('Draft for first')
                staff.get_by_text('Решить заявку и завершить диалог', exact=True).click()
                staff.get_by_label('Что сделано').fill('Monitor repaired')
                staff.get_by_role('button', name='Подтвердить решение').click()
                expect(staff.locator('#support-queue')).not_to_contain_text('First issue')
                first.bring_to_front()
                expect(first.locator('#support-status')).to_contain_text('Диалог завершён', timeout=12000)
                expect(first.locator('#support-messages')).to_contain_text('Monitor repaired', timeout=12000)
                expect(first.locator('#support-queue')).not_to_contain_text('First issue', timeout=12000)
                expect(owner.locator('#support-comment')).to_have_value('Draft for second')
                first.get_by_role('button', name='Подтвердить закрытие').click()
                first.get_by_role('link', name='Выполненные', exact=True).first.click()
                expect(first.get_by_text('№1 · First issue', exact=True)).to_be_visible()
                submit(staff, 'Created for employee', requester=1)
                owner.bring_to_front()
                expect(owner.locator('#support-queue')).to_contain_text('Created for employee', timeout=12000)
                browser.close()
            print('PASS: user and admin submission, separate open dialogs, retained drafts, live claiming, chat replies and archive.')
        finally:
            server.shutdown()
            thread.join(timeout=3)
            fixture.close()


if __name__ == '__main__':
    main()
