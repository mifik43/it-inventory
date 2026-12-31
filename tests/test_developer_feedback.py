from email import policy
from email.parser import BytesParser
from io import BytesIO
from pathlib import Path

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader

from models import LoginWindow, User, db
from templates.auth.session_security import browser_csrf_token, credential_stamp, enforce_browser_security
from templates.auth.login_sessions import issue_session
from templates.developer_feedback.routes import developer_feedback_bp, reserve_feedback_attempt
from developer_feedback_mail_sink import FeedbackMailSink

PATH = '/developer-feedback/'


@pytest.fixture
def app(tmp_path):
    app = Flask('feedback-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='synthetic-feedback', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '{% for category,msg in get_flashed_messages(with_categories=True) %}{{ msg }}{% endfor %}{% block content %}{% endblock %}'}), app.jinja_loader])
    app.jinja_env.globals['browser_action_csrf'] = browser_csrf_token
    app.register_blueprint(developer_feedback_bp)
    app.before_request(enforce_browser_security)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        for uid in (1, 2):
            db.session.add(User(id=uid, username=f'synthetic_user_{uid}', password_hash='unused', is_active=True))
        db.session.commit()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


def login(app, uid=1):
    client = app.test_client()
    client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
    with app.app_context():
        stamp = credential_stamp(db.session.get(User, uid))
        with client.session_transaction() as state:
            state.update(user_id=uid, credential_stamp=stamp, browser_csrf_token='synthetic-csrf-token')
            issue_session(uid, state)
            db.session.commit()
    return client


def data(**kw):
    return {'csrf_token': 'synthetic-csrf-token', 'subject': 'Идея', 'message': 'Синтетическое письмо.', **kw}


@pytest.mark.parametrize('bad, status', [
    ({'csrf_token': 'bad'}, 403), ({'to': 'other@example.invalid'}, 400),
    ({'subject': ['one', 'two']}, 400), ({'subject': 'one\r\nBcc: other@example.invalid'}, 400),
    ({'subject': 'a' * 121}, 400), ({'message': 'a' * 3001}, 400),
    ({'message': 'a\x00b'}, 400), ({'message': ' '}, 400),
])
def test_bad_input(app,bad,status):
    assert login(app).post(PATH, data=data(**bad)).status_code == status
    with app.app_context():
        assert LoginWindow.query.count() == 0


def test_private_and_disabled(app):
    assert app.test_client().get(PATH).status_code == 401
    client = login(app)
    assert 'не настроен' in client.get(PATH).text
    assert client.post(PATH, data=data()).status_code == 503
    assert client.post(PATH, data=data(), headers={'Origin':'https://other.invalid'}).status_code == 403
    assert client.post(PATH, json=data()).status_code == 415
    assert client.post(PATH, data=data(file=(BytesIO(b'x'), 'file.txt'))).status_code == 415
    assert client.post(PATH, data=data(message='a' * 50000)).status_code == 413


def test_real_tls_and_failure(app, tmp_path, monkeypatch):
    with FeedbackMailSink(tmp_path) as sink:
        monkeypatch.setenv('SSL_CERT_FILE', str(sink.cert))
        app.config.update(sink.configuration())
        person = login(app)
        payload = data(message='Синтетическое письмо.\r\nСпасибо.')
        sent = person.post(PATH, data=payload)
        assert sent.status_code == 303
        assert 'no-store' in sent.headers['Cache-Control']
        assert 'Почтовый сервер принял сообщение' in person.get(PATH).text
        assert len(sink.messages) == 1
        envelope, raw = sink.messages[0]
        msg = BytesParser(policy=policy.default).parsebytes(raw)
        assert len(envelope) == 2 and envelope[1].lower().startswith(b'rcpt to:<developer@example.invalid>')
        assert msg['From'] == 'inventory@example.invalid' and msg['To'] == 'developer@example.invalid'
        assert msg['Subject'] == '[IT Inventory] Идея'
        assert msg.get_content().replace('\r\n','\n').strip() == 'Синтетическое письмо.\nСпасибо.'
        assert msg['Reply-To'] is None and not msg.is_multipart() and b'synthetic_user_' not in raw
        assert person.post(PATH, data=payload).status_code == 429
        sink.server.reject = True
        fail = login(app,2).post(PATH,data=payload)
        assert fail.status_code == 502 and 'Спасибо.' in fail.text
        assert len(sink.messages) == 1


def test_installation_quota(app):
    with app.app_context():
        for uid in range(100,130):
            assert reserve_feedback_attempt(uid) == 0
        assert reserve_feedback_attempt(130) > 0


def test_invalid_mail_settings(app):
    from templates.developer_feedback.routes import mail_settings
    app.config.update(DEVELOPER_FEEDBACK_TO='one@example.invalid, two@example.invalid',
                      DEVELOPER_FEEDBACK_FROM='sender@example.invalid',
                      DEVELOPER_FEEDBACK_SMTP_HOST='127.0.0.1')
    with app.app_context():
        assert mail_settings() is None
        app.config['DEVELOPER_FEEDBACK_TO'] = 'developer@example.invalid'
        app.config['DEVELOPER_FEEDBACK_SMTP_MODE'] = 'plain'
        assert mail_settings() is None
        app.config['DEVELOPER_FEEDBACK_SMTP_MODE'] = 'ssl'
        app.config['DEVELOPER_FEEDBACK_SMTP_USER'] = 'synthetic'
        assert mail_settings() is None


def test_starttls_has_no_plaintext_fallback(app, monkeypatch):
    import smtplib
    from templates.developer_feedback.routes import MailSettings, send_feedback

    calls = []

    class Fake:
        def __init__(self, *args, **kwargs):
            calls.append('connect')
        def ehlo(self):
            calls.append('ehlo')
        def starttls(self, **kwargs):
            calls.append('starttls')
            raise smtplib.SMTPNotSupportedError('synthetic no TLS')
        def login(self, *args):
            calls.append('login')
        def send_message(self, *args, **kwargs):
            calls.append('send')
        def quit(self):
            calls.append('quit')
        def close(self):
            calls.append('close')

    monkeypatch.setattr(smtplib, 'SMTP', Fake)
    settings = MailSettings('developer@example.invalid','sender@example.invalid','127.0.0.1',587,'starttls','test','synthetic')
    with pytest.raises(smtplib.SMTPNotSupportedError):
        send_feedback(settings, 'Subject', 'Synthetic')
    assert calls == ['connect','ehlo','starttls','quit']


def test_per_account_hour_limit(app, monkeypatch):
    from templates.developer_feedback import routes
    clock = [36001]
    class Clock:
        @staticmethod
        def time():
            return clock[0]
    monkeypatch.setattr(routes, 'time', Clock)
    with app.app_context():
        for _ in range(5):
            assert reserve_feedback_attempt(1) == 0
            assert reserve_feedback_attempt(1) > 0
            clock[0] += 60
        assert reserve_feedback_attempt(1) > 0
        assert reserve_feedback_attempt(2) == 0
