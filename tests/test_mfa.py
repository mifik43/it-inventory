"""Synthetic MFA flow tests against SQLite or an explicitly designated local PG DB."""
import os
import re
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from cryptography.fernet import Fernet
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader
from sqlalchemy.engine import make_url

from models import (
    AuditEvent,
    LoginSession,
    MfaChallenge,
    MfaCredential,
    MfaRecoveryCode,
    User,
    db,
)
from templates.auth import mfa
from templates.auth.login_sessions import now
from templates.auth.session_security import browser_csrf_token, enforce_browser_security
from templates.auth.users import bluprint_user_routes
from templates.base.database_helper import init_db
from templates.chat import chat_models  # noqa: F401 - import subscription metadata before create_all

PASSWORD = 'test-admin-password'
CREDS = {'username': 'admin', 'password': PASSWORD}


@pytest.fixture
def accounts(tmp_path, monkeypatch):
    uri = os.environ.get('MFA_TEST_DATABASE_URI', 'sqlite://')
    if uri != 'sqlite://':
        url = make_url(uri)
        assert (os.environ.get('ALLOW_DESTRUCTIVE_TEST_DB') == '1' and url.get_backend_name() == 'postgresql'
                and url.database == 'test_mfa' and url.host in ('localhost', '127.0.0.1', '::1'))
    app = Flask('mfa-test', root_path=str(Path(__file__).resolve().parents[1]),
                instance_path=str(tmp_path))
    app.config.update(TESTING=True, SECRET_KEY='test-only', PUBLIC_ORIGIN='http://localhost',
                      SQLALCHEMY_DATABASE_URI=uri)
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader,
    ])
    app.jinja_env.globals['browser_action_csrf'] = browser_csrf_token
    app.register_blueprint(bluprint_user_routes)
    app.add_url_rule('/', 'index', lambda: '')
    app.before_request(enforce_browser_security)
    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    clock = [1_800_000_000]
    monkeypatch.setattr(mfa, 'time', SimpleNamespace(time=lambda: clock[0]))
    db.init_app(app)
    with app.app_context():
        db.drop_all()
    init_db(app)
    yield app, clock
    with app.app_context():
        db.session.remove()
        db.drop_all()


def client_for(app):
    client = app.test_client()
    client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
    return client


def csrf(client):
    with client.session_transaction() as state:
        return state.get('browser_csrf_token')


def post(client, route, **data):
    return client.post(route, data={'csrf_token': csrf(client), **data})


def totp(secret, clock):
    return mfa.code_for(secret, clock[0] // 30)


def next_code(secret, clock):
    clock[0] += 30
    return totp(secret, clock)


def enroll(client, clock):
    assert client.post('/users/login', data=CREDS).status_code == 302
    assert client.get('/users/mfa').status_code == 200
    assert post(client, '/users/mfa/start', current_password=PASSWORD).status_code == 302
    response = client.get('/users/mfa')
    assert response.status_code == 200 and 'no-store' in response.headers['Cache-Control']
    assert "default-src 'none'" in response.headers['Content-Security-Policy']
    secret = re.search(r'id="mfa-secret">([A-Z2-7]{32})<', response.text).group(1)
    assert 'data:image/png;base64,' in response.text
    with client.session_transaction() as state:
        assert secret not in str(dict(state))
        pending = state['mfa_enroll']
    with client.application.app_context():
        row = MfaChallenge.query.one()
        assert secret not in row.secret_encrypted and pending != row.token_hash
    response = post(client, '/users/mfa/confirm', mfa_code=totp(secret, clock))
    assert response.status_code == 200
    codes = re.findall(r'<code>([0-9A-F-]{35})</code>', response.text)
    assert len(codes) == 10 and len(set(codes)) == 10
    assert response.headers['Cache-Control'] == 'no-store'
    with client.session_transaction() as state:
        assert 'user_id' not in state and secret not in str(dict(state)) and codes[0] not in str(dict(state))
    with client.application.app_context():
        record = MfaCredential.query.one()
        assert secret not in record.secret_encrypted
        stored = {r.digest for r in MfaRecoveryCode.query.all()}
        assert len(stored) == 10 and not stored.intersection(codes)
        assert MfaChallenge.query.count() == 0
    return secret, codes


def pending(client):
    response = client.post('/users/login', data=CREDS)
    assert response.status_code == 302 and response.location.endswith('/users/mfa-login')
    assert client.get('/users/profile').status_code == 401
    assert client.get('/users/mfa').status_code == 401
    with client.session_transaction() as state:
        assert 'user_id' not in state and 'login_nonce' not in state
    assert client.get('/users/mfa-login').status_code == 200


def test_setup_login_expiry_replay_and_recovery(accounts):
    app, clock = accounts
    client, old = client_for(app), client_for(app)
    assert old.post('/users/login', data=CREDS).status_code == 302
    secret, codes = enroll(client, clock)
    assert old.get('/users/profile').status_code == 401
    pending(client)
    assert post(client, '/users/mfa-login', csrf_token='invalid', mfa_code=totp(secret, clock)).status_code == 403
    # Enrollment consumes the TOTP timestep, which cannot authenticate again.
    assert post(client, '/users/mfa-login', mfa_code=totp(secret, clock)).status_code == 401
    other = client_for(app)
    pending(other)
    new = next_code(secret, clock)
    assert post(client, '/users/mfa-login', mfa_code=new).status_code == 302
    assert client.get('/users/profile').status_code == 200
    assert post(other, '/users/mfa-login', mfa_code=new).status_code == 401
    assert post(other, '/users/mfa-login', mfa_code=codes[0]).status_code == 302
    third = client_for(app)
    pending(third)
    assert post(third, '/users/mfa-login', mfa_code=codes[0]).status_code == 401
    with app.app_context():
        assert MfaRecoveryCode.query.count() == 9
        assert MfaCredential.query.one().last_counter == clock[0] // 30
        assert AuditEvent.query.filter_by(action='mfa_enabled').count() == 1
        assert AuditEvent.query.filter_by(action='mfa_verified').count() == 2
        for row in MfaChallenge.query.all():
            row.expires_at = now() - timedelta(seconds=1)
        db.session.commit()
    assert post(third, '/users/mfa-login', mfa_code=codes[1]).status_code == 302
    assert third.get('/users/profile').status_code == 401


def test_disable_regenerate_and_sensitive_reauth_need_second_factor(accounts):
    app, clock = accounts
    client = client_for(app)
    secret, codes = enroll(client, clock)
    pending(client)
    assert post(client, '/users/mfa-login', mfa_code=next_code(secret, clock)).status_code == 302
    assert client.get('/users/mfa').status_code == 200
    # Valid password alone and wrong password+valid second factor cannot disable.
    assert post(client, '/users/mfa/disable', current_password=PASSWORD, mfa_code='bad').status_code == 302
    assert post(client, '/users/mfa/disable', current_password='wrong', mfa_code=codes[0]).status_code == 302
    assert client.get('/users/mfa/disable').status_code == 405
    with app.app_context():
        assert MfaCredential.query.count() == 1 and MfaRecoveryCode.query.count() == 10
    assert post(client, '/users/change_password', old_password=PASSWORD, new_password='updated password',
                confirm_password='updated password', mfa_code='bad').status_code == 200
    assert post(client, '/users/sessions/revoke-others', current_password=PASSWORD, mfa_code='bad').status_code == 302
    response = post(client, '/users/mfa/recovery', current_password=PASSWORD, mfa_code=codes[0])
    assert response.status_code == 200 and codes[0] not in response.text
    replacement = re.findall(r'<code>([0-9A-F-]{35})</code>', response.text)
    assert len(replacement) == 10
    pending(client)
    assert post(client, '/users/mfa-login', mfa_code=codes[1]).status_code == 401
    assert post(client, '/users/mfa-login', mfa_code=replacement[0]).status_code == 302
    client.get('/users/mfa')
    assert post(client, '/users/mfa/disable', current_password=PASSWORD, mfa_code=replacement[1]).status_code == 302
    assert client.get('/users/profile').status_code == 401
    with app.app_context():
        assert MfaCredential.query.count() == MfaRecoveryCode.query.count() == LoginSession.query.count() == 0
    assert client.post('/users/login', data=CREDS).location == '/'


def test_challenge_is_bounded_and_password_change_invalidates_pending(accounts):
    app, clock = accounts
    client = client_for(app)
    _, codes = enroll(client, clock)
    pending(client)
    for _ in range(mfa.MAX_CHALLENGE_ATTEMPTS):
        assert post(client, '/users/mfa-login', mfa_code='bad').status_code == 401
    assert post(client, '/users/mfa-login', mfa_code=codes[0]).status_code == 302
    assert client.get('/users/profile').status_code == 401
    pending(client)
    with app.app_context():
        user = User.query.filter_by(username='admin').one()
        from templates.auth.policy import hash_password
        user.password_hash = hash_password('updated password')
        db.session.commit()
    assert post(client, '/users/mfa-login', mfa_code=codes[0]).status_code == 302
    assert client.get('/users/profile').status_code == 401


def test_missing_vault_key_does_not_fall_back(accounts, monkeypatch):
    app, clock = accounts
    client = client_for(app)
    secret, codes = enroll(client, clock)
    monkeypatch.delenv('PASSWORD_VAULT_KEY')
    pending(client)
    assert post(client, '/users/mfa-login', mfa_code=next_code(secret, clock)).status_code == 401
    assert client.get('/users/profile').status_code == 401
    assert post(client, '/users/mfa-login', mfa_code=codes[0]).status_code == 302


def test_rfc_6238_vector_and_clock_window():
    # RFC 6238 Appendix B, SHA1 test secret; truncate the standard 8-digit
    # expected result to six digits (RFC 4226 uses a configurable digit count).
    import base64
    secret = base64.b32encode(b'12345678901234567890').decode('ascii')
    assert mfa.code_for(secret, 59 // 30) == '287082'
    assert mfa.matching_counter(secret, '287082', at=59) == 1
    assert mfa.matching_counter(secret, '287082', last=1, at=59) is None
