"""Synthetic HTTP/SSE authorization regression: no KKM devices or network."""
import queue

import pytest
from flask import Flask, has_app_context

from models import LoginSession, ModuleSettings, User, UserRole, db
from templates.auth.login_sessions import revoke_user_sessions
from templates.auth.policy import hash_password
from templates.auth.session_security import credential_stamp
from templates.chat import chat_models  # noqa: F401 - register related tables before create_all
from templates.kkm import kkm_routes
from templates.kkm.kkm_routes import bluprint_kkm
from templates.roles.database_roles import save_role, save_role_permissions
from templates.roles.permissions import Permissions as P, Role
from auth_fixture import fixture_login


class FakeBroadcaster:
    def __init__(self):
        self.listeners = []

    def listen(self):
        q = queue.Queue(maxsize=20)
        self.listeners.append(q)
        return q

    def remove_listener(self, q):
        self.listeners.remove(q)

    def publish(self, message):
        for q in self.listeners:
            q.put_nowait(message)


@pytest.fixture
def sse(monkeypatch):
    app = Flask('kkm-stream-test')
    app.config.update(TESTING=True, SECRET_KEY='test-only', SQLALCHEMY_DATABASE_URI='sqlite://')
    db.init_app(app)
    app.register_blueprint(bluprint_kkm)
    broadcast = FakeBroadcaster()
    monkeypatch.setattr(kkm_routes, 'broadcaster', broadcast)
    monkeypatch.setattr(kkm_routes, 'SSE_HEARTBEAT_SECONDS', 0)
    with app.app_context():
        db.create_all()
        allowed = Role(None, 'KKM global', permissions={P.kkm_read, P.organizations_manage_all})
        local = Role(None, 'KKM local', permissions={P.kkm_read})
        save_role(allowed, db=db.session, commit=False)
        save_role(local, db=db.session, commit=False)
        for uid, role in [(1, allowed), (2, local)]:
            db.session.add(User(id=uid, username=f'test-{uid}', password_hash='synthetic', is_active=True))
            db.session.flush()
            db.session.add(UserRole(user_id=uid, role_id=role.id))
        db.session.commit()
    def sign_in(uid, *, legacy=False):
        client = app.test_client()
        with app.app_context(), client.session_transaction() as state:
            state.update(user_id=uid, credential_stamp=credential_stamp(db.session.get(User, uid)))
            if not legacy:
                fixture_login(client, state)
        return client
    return app, broadcast, sign_in, allowed


def test_unauthorized_requests_do_not_register_sse_listener(sse):
    app, broadcaster, sign_in, _ = sse
    for client in (app.test_client(), sign_in(2), sign_in(1, legacy=True)):
        assert client.get('/kkm/api/events', buffered=False).status_code in (401, 403)
        assert broadcaster.listeners == []
    with app.app_context():
        db.session.add(ModuleSettings(module_key='kkm', display_name='KKM', is_enabled=False))
        db.session.commit()
    assert sign_in(1).get('/kkm/api/events', buffered=False).status_code == 403
    assert broadcaster.listeners == []


def open_stream(client, broadcaster):
    response = client.get('/kkm/api/events', buffered=False)
    assert response.status_code == 200
    assert response.mimetype == 'text/event-stream'
    assert response.headers['Cache-Control'] == 'no-store'
    assert response.headers['X-Accel-Buffering'] == 'no'
    output = iter(response.response)
    assert b'"type": "connected"' in next(output)
    assert len(broadcaster.listeners) == 1
    assert not has_app_context()
    return response, output


def test_authorized_stream_events_heartbeat_and_client_disconnect(sse):
    _, broadcaster, sign_in, _ = sse
    response, output = open_stream(sign_in(1), broadcaster)
    try:
        broadcaster.publish('data: {"type":"synthetic"}\n\n')
        assert next(output) == b'data: {"type":"synthetic"}\n\n'
        assert not has_app_context()
        assert next(output) == b': keepalive\n\n'
        assert not has_app_context()
    finally:
        response.close()
    assert broadcaster.listeners == []


@pytest.mark.parametrize('change', ['revoke', 'deactivate', 'password', 'expire', 'module', 'kkm_right', 'global_right'])
@pytest.mark.parametrize('queued_event', [False, True])
def test_open_stream_closes_on_security_change_before_next_yield(sse, change, queued_event):
    app, broadcaster, sign_in, role = sse
    client = sign_in(1)
    response, output = open_stream(client, broadcaster)
    if queued_event:
        broadcaster.publish('data: {"type":"synthetic sensitive"}\n\n')
    with app.app_context():
        user = db.session.get(User, 1)
        if change == 'revoke':
            revoke_user_sessions(user.id)
        elif change == 'deactivate':
            user.is_active = False
        elif change == 'password':
            user.password_hash = hash_password('synthetic-new-password')
        elif change == 'expire':
            from datetime import datetime
            LoginSession.query.filter_by(user_id=1).first().expires_at = datetime(2000,1,1)
        elif change == 'module':
            db.session.add(ModuleSettings(module_key='kkm',display_name='KKM',is_enabled=False))
        else:
            role.permissions = {P.organizations_manage_all} if change == 'kkm_right' else {P.kkm_read}
            save_role_permissions(role, db=db.session, commit=False)
        db.session.commit()
    try:
        with pytest.raises(StopIteration):
            next(output)
    finally:
        response.close()
    assert not has_app_context()
    assert broadcaster.listeners == []
    assert client.get('/kkm/api/events', buffered=False).status_code in (401,403)
    assert broadcaster.listeners == []
