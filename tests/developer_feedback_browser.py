"""Actual application plus disposable PostgreSQL/browser and loopback TLS mail fixture."""
import os
import sys
import tempfile
from pathlib import Path
from threading import Thread
from email import policy
from email.parser import BytesParser

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / 'tests')]
os.environ['KKM_POLLER_ENABLED'] = 'false'
os.environ['MONITOR_WATCHDOG'] = 'false'
os.environ['RECURRING_TASKS_BACKGROUND'] = 'false'

from config import config
from developer_feedback_mail_sink import FeedbackMailSink
from models import Organization, Role, User, UserRole, db
from templates.auth.policy import hash_password


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def main():
    database = config.SQLALCHEMY_DATABASE_URI
    if (os.getenv('ALLOW_DESTRUCTIVE_TEST_DB') != '1'
            or database.database != os.getenv('TEST_DATABASE_NAME', 'test_db')
            or database.host not in {'localhost', '127.0.0.1', '::1'}
            or database.get_backend_name() != 'postgresql'):
        raise RuntimeError('Developer feedback browser requires isolated test PostgreSQL.')
    with tempfile.TemporaryDirectory(prefix='developer-feedback-browser-') as tmp:
        with FeedbackMailSink(tmp) as sink:
            os.environ['SSL_CERT_FILE'] = str(sink.cert)
            for key, value in sink.configuration().items():
                setattr(config, key, value)
            from app import app
            from templates.base.database_helper import init_db
            app.instance_path = tmp
            app.config.update(sink.configuration())
            with app.app_context():
                db.drop_all()
                db.create_all()
                init_db(app)
                org = Organization(name='Developer feedback fixture')
                db.session.add(org)
                db.session.flush()
                for username, role_name in [('fixture_feedback_reader', 'Reader'),
                                             ('fixture_feedback_applicant', 'Заявитель HelpDesk')]:
                    user = User(username=username, organization_id=org.id, is_active=True,
                                password_hash=hash_password('synthetic-feedback-pass'))
                    db.session.add(user)
                    db.session.flush()
                    db.session.add(UserRole(user_id=user.id, role_id=Role.query.filter_by(name=role_name).one().id))
                db.session.commit()
            server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
            origin = f'http://127.0.0.1:{server.server_port}'
            app.config['PUBLIC_ORIGIN'] = origin
            Thread(target=server.serve_forever, daemon=True).start()
            try:
                with sync_playwright() as pw:
                    args = {'headless': True, 'args': ['--no-sandbox', '--disable-dev-shm-usage']}
                    if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                        args['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                    browser = pw.chromium.launch(**args)

                    def login(username, width):
                        context = browser.new_context(viewport={'width': width, 'height': 844}, service_workers='block')
                        context.route('**/*', lambda route: route.continue_()
                                      if route.request.url.startswith(origin + '/') else route.abort())
                        page = context.new_page()
                        page.goto(origin + '/users/login')
                        page.locator('[name=username]').fill(username)
                        page.locator('[name=password]').fill('synthetic-feedback-pass')
                        page.get_by_role('button', name='Войти', exact=True).click()
                        page.wait_for_load_state('load')
                        return context, page

                    def open_feedback(page):
                        toggle = page.locator('.menu-toggle')
                        if toggle.is_visible() and toggle.get_attribute('aria-expanded') == 'false':
                            toggle.click()
                        link = page.locator('a[href="/developer-feedback/"]').filter(has_text='Написать разработчику')
                        expect(link).to_be_visible(timeout=12000)
                        link.click()
                        expect(page.locator('h1')).to_have_text('Написать разработчику')
                        expect(page.locator('#feedback-subject')).to_be_empty()
                        expect(page.locator('#feedback-message')).to_be_empty()
                        assert page.locator('form[action="/developer-feedback/"] [name=csrf_token]').input_value()

                    def submit(page, subject, body):
                        page.locator('#feedback-subject').fill(subject)
                        page.locator('#feedback-message').fill(body)
                        with page.expect_response(lambda response: response.url == origin + '/developer-feedback/'
                                                  and response.request.method == 'POST') as submission:
                            page.locator('form[action="/developer-feedback/"] button[type=submit]').click()
                        return submission.value.status

                    context, desktop = login('fixture_feedback_reader', 1280)
                    open_feedback(desktop)
                    assert sink.messages == []
                    assert submit(desktop, 'Пожелание', 'Синтетическое письмо с ПК.') == 303
                    expect(desktop.get_by_text('Почтовый сервер принял сообщение разработчику.', exact=False)).to_be_visible()
                    assert len(sink.messages) == 1
                    desktop.reload()
                    assert len(sink.messages) == 1
                    assert submit(desktop, 'Ещё тема', 'Черновик после лимита.') == 429
                    expect(desktop.get_by_text('Лимит отправки достигнут.', exact=False)).to_be_visible()
                    expect(desktop.locator('#feedback-subject')).to_have_value('Ещё тема')
                    expect(desktop.locator('#feedback-message')).to_have_value('Черновик после лимита.')
                    assert len(sink.messages) == 1
                    desktop.set_viewport_size({'width': 390, 'height': 844})
                    desktop.goto(origin + '/')
                    open_feedback(desktop)
                    assert desktop.locator('#feedback-message').evaluate(
                        '(el)=>el.getBoundingClientRect().right<=window.innerWidth&&el.getBoundingClientRect().left>=0')
                    context.close()

                    applicant, phone = login('fixture_feedback_applicant', 390)
                    expect(phone.locator('.applicant-header')).to_be_visible()
                    open_feedback(phone)
                    assert phone.locator('#feedback-message').evaluate(
                        '(el)=>el.getBoundingClientRect().right<=window.innerWidth&&el.getBoundingClientRect().left>=0')
                    assert submit(phone, 'С телефона', 'Синтетическое письмо заявителя.') == 303
                    expect(phone.get_by_text('Почтовый сервер принял сообщение разработчику.', exact=False)).to_be_visible()
                    assert len(sink.messages) == 2
                    assert phone.request.get(origin + '/devices').status == 403
                    applicant.close()
                    browser.close()
            finally:
                server.shutdown()

            for (envelope, raw), subject, body in zip(sink.messages, ['Пожелание', 'С телефона'],
                                                     ['Синтетическое письмо с ПК.', 'Синтетическое письмо заявителя.']):
                mail = BytesParser(policy=policy.default).parsebytes(raw)
                assert len(envelope) == 2 and envelope[1].lower().startswith(b'rcpt to:<developer@example.invalid>')
                assert mail['To'] == 'developer@example.invalid' and mail['From'] == 'inventory@example.invalid'
                assert mail['Subject'] == '[IT Inventory] ' + subject and mail.get_content().strip() == body
                assert mail['Reply-To'] is None and not mail.is_multipart()
                assert b'fixture_feedback_' not in raw
            print('Developer feedback browser OK: desktop/mobile menu, applicant-only route, real trusted TLS SMTP, fixed recipient, PRG, cooldown and retained draft')


if __name__ == '__main__':
    main()
