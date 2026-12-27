"""Synthetic events: actual rejected HTTP requests, bounded counters and ACL."""
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import event

from models import AuditEvent, Permission, Role, SecuritySignal, UserRole, db
from templates.activity.audit import audit_bp
from templates.activity.notifications import notifications_bp
from templates.activity.security_signals import (
    MAX_COUNT,
    RETENTION,
    current_window,
    record_signal,
)
from templates.auth import throttle
from templates.auth.users import bluprint_user_routes
from templates.documents.documents import bluprint_documents
from tests.test_sites import app, login  # noqa: F401 - shared isolated SQLite fixtures


@pytest.fixture
def center_app(app):  # noqa: F811 - pytest injects the imported fixture
    for bp in (audit_bp, notifications_bp, bluprint_documents, bluprint_user_routes):
        app.register_blueprint(bp)
    app.add_url_rule('/', 'index', lambda: '')
    with app.app_context():
        # Local auditor can view only their actual organization, not global counters.
        role = Role(name='LocalAuditor', permissions=[Permission.query.filter_by(name='audit_view').one()])
        db.session.add(role)
        db.session.flush()
        db.session.add(UserRole(user_id=2, role_id=role.id))
        db.session.commit()
    return app


def test_login_and_origin_rejections_are_anonymous(center_app, monkeypatch):
    import templates.activity.security_signals as signals
    at = datetime(2026, 12, 27, 8, 30)
    monkeypatch.setattr(signals, 'current_window', lambda: at)
    # Keep auth quota period stable across this test's sequence.
    monkeypatch.setattr(throttle.time, 'time', lambda: 1800000000)
    client = center_app.test_client()
    client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
    values = {'username': 'private-attempt-name', 'password': 'private-attempt-password'}
    for _ in range(10):
        assert client.post('/users/login', data=values).status_code == 200
    assert client.post('/users/login', data=values).status_code == 429
    for _ in range(5):
        response = client.post('/users/login', data=values,
                               headers={'Origin': 'http://private-origin.test'})
        assert response.status_code == 403
    with center_app.app_context():
        rows = SecuritySignal.query.order_by(SecuritySignal.kind).all()
        assert {r.kind: r.count for r in rows} == {
            'login_failed': 10, 'auth_throttled': 1, 'origin_rejected': 5,
        }
        assert all(r.window_start == at for r in rows)
        assert set(SecuritySignal.__table__.columns.keys()) == {'window_start', 'kind', 'count'}
        assert AuditEvent.query.count() == 0


def test_center_scoped_warning_and_notification(center_app):
    with center_app.app_context():
        now = datetime.now(UTC).replace(tzinfo=None)
        db.session.add_all([
            SecuritySignal(window_start=current_window(now), kind='auth_throttled', count=1),
            AuditEvent(organization_id=1, actor_id=1, actor='local-marker', resource='accounts',
                       action='mfa_disabled', record_id=1, created_at=now),
            AuditEvent(organization_id=2, actor_id=2, actor='foreign-marker <svg onload=alert(1)>', resource='accounts',
                       action='mfa_failed', record_id=2, created_at=now),
            AuditEvent(organization_id=None, actor_id=1, actor='global-marker', resource='roles',
                       action='update', record_id=8, created_at=now),
            AuditEvent(organization_id=2, actor_id=2, actor='ordinary-marker', resource='devices',
                       action='update', record_id=3, created_at=now),
            AuditEvent(organization_id=2, actor_id=2, actor='old-marker', resource='accounts',
                       action='mfa_failed', record_id=2, created_at=now-timedelta(days=8)),
        ])
        db.session.commit()
    assert center_app.test_client().get('/audit/security').status_code == 403
    reader = login(center_app, 3)
    assert reader.get('/audit/security').status_code == 403
    assert 'События безопасности' not in reader.get('/notifications/').text
    local = login(center_app, 2, org=2)
    page = local.get('/audit/security')
    assert page.status_code == 200
    assert 'foreign-marker' in page.text and '&lt;svg' in page.text and '<svg onload' not in page.text
    for marker in ('local-marker', 'global-marker', 'ordinary-marker', 'old-marker', 'Отклонено по лимиту попыток'):
        assert marker not in page.text
    assert 'Есть предупреждения за последние 24 часа' in local.get('/notifications/').text
    assert login(center_app, 2, org=1).get('/audit/security').status_code == 403
    assert login(center_app, 2, org='all').get('/audit/security').status_code == 403
    scoped_admin = login(center_app, 1, org=1)
    text = scoped_admin.get('/audit/security').text
    assert 'local-marker' in text and 'global-marker' not in text and 'foreign-marker' not in text
    assert 'Отклонено по лимиту попыток' not in text
    global_admin = login(center_app, 1, org='all')
    text = global_admin.get('/audit/security').text
    assert all(marker in text for marker in ('local-marker', 'global-marker', 'foreign-marker', 'Отклонено по лимиту попыток'))
    assert global_admin.post('/audit/security').status_code == 405
    with center_app.app_context():
        assert SecuritySignal.query.count() == 1
    # Revocation also removes the page and its notification from a live session.
    with center_app.app_context():
        role = Role.query.filter_by(name='LocalAuditor').one()
        role.permissions.clear()
        db.session.commit()
    assert local.get('/audit/security').status_code == 403
    assert 'События безопасности' not in local.get('/notifications/').text


def test_counter_cap_retention_and_saturation_cache(center_app):
    with center_app.app_context():
        now = current_window()
        db.session.add_all([
            SecuritySignal(window_start=now, kind='login_failed', count=MAX_COUNT-1),
            SecuritySignal(window_start=now-RETENTION-timedelta(minutes=5), kind='origin_rejected', count=9),
        ])
        db.session.commit()
        record_signal('login_failed')
        record_signal('login_failed')  # detects saturated DB row
        statements = []
        def capture(conn, cursor, statement, params, context, executemany):
            statements.append(statement)
        event.listen(db.engine, 'before_cursor_execute', capture)
        try:
            for _ in range(100):
                record_signal('login_failed')
            assert not statements
        finally:
            event.remove(db.engine, 'before_cursor_execute', capture)
        row = SecuritySignal.query.one()
        assert row.count == MAX_COUNT and row.kind == 'login_failed'
        with pytest.raises(ValueError):
            record_signal('untrusted')


def test_security_counter_failure_cannot_allow_origin_request(center_app):
    with center_app.app_context():
        SecuritySignal.__table__.drop(db.engine)
    client = center_app.test_client()
    response = client.post('/users/login', data={'username': 'private', 'password': 'private'},
                           headers={'Origin': 'http://foreign.test'})
    assert response.status_code == 403


def test_security_center_full_postgresql_app(logged_in_admin):
    with logged_in_admin.application.app_context():
        # Exercise the PostgreSQL upsert rather than merely creating a fixture row.
        for _ in range(3):
            record_signal('auth_throttled')
        row = SecuritySignal.query.filter_by(kind='auth_throttled').one()
        assert row.count == 3
    response = logged_in_admin.get('/audit/security')
    assert response.status_code == 200
    assert 'Отклонено по лимиту попыток' in response.text
    assert 'Предупреждения безопасности за сутки' in response.text
    assert 'Есть предупреждения за последние 24 часа' in response.text
