"""Regression tests for private legacy files and accurate server-side session metadata."""
from datetime import UTC, datetime, timedelta
from pathlib import Path

from models import LoginSession, Note, Role, User, UserRole, db
from templates.auth.policy import hash_password


def test_unknown_static_uploads_stay_private_even_for_authenticated_users(logged_in_admin, monkeypatch, tmp_path):
    app = logged_in_admin.application
    static = tmp_path / 'static'
    uploads = static / 'uploads'
    uploads.mkdir(parents=True)
    (uploads / 'legacy-export.txt').write_text('synthetic private data')
    (uploads / 'legacy-executable.html').write_text('<p>Synthetic upload</p>')
    (static / 'public.css').write_text('body {}')
    monkeypatch.setattr(app, 'static_folder', str(static))
    for client in (logged_in_admin, app.test_client()):
        assert client.get('/static/public.css').status_code == 200
        assert client.get('/static/uploads/legacy-export.txt').status_code == 404
        assert client.get('/static/uploads/legacy-executable.html').status_code == 404


def test_server_side_sessions_respect_revocation_and_expiry(logged_in_admin):
    app = logged_in_admin.application
    marker = '<b>literal display name</b>'
    with app.app_context():
        user = User(username='session-reader', full_name=marker, password_hash=hash_password('synthetic-password'),
                    is_active=True)
        inactive = User(username='inactive-employee', password_hash=hash_password('synthetic-password'),
                        is_active=False)
        db.session.add_all([user, inactive])
        db.session.flush()
        db.session.add(UserRole(user_id=user.id, role_id=Role.query.filter_by(name='Reader').one().id))
        db.session.add_all([
            LoginSession(token_hash='a' * 64, user_id=user.id, expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)),
            LoginSession(token_hash='b' * 64, user_id=user.id, expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=2)),
            LoginSession(token_hash='c' * 64, user_id=user.id, expires_at=datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=1)),
            LoginSession(token_hash='d' * 64, user_id=inactive.id, expires_at=datetime.now(UTC).replace(tzinfo=None) + timedelta(hours=1)),
        ])
        db.session.commit()
        uid = user.id
    url = '/monitoring/api/sessions'
    response = logged_in_admin.get(url)
    assert response.status_code == 200
    rows = {r['username']: r for r in response.json['sessions']}
    assert rows['session-reader']['session_count'] == 2
    assert rows['session-reader']['full_name'] == marker
    assert rows['session-reader']['role'] == 'Reader'
    assert 'inactive-employee' not in rows
    assert 'token_hash' not in response.text and 'a' * 64 not in response.text
    with app.app_context():
        LoginSession.query.filter_by(user_id=uid).delete()
        db.session.commit()
    assert 'session-reader' not in {r['username'] for r in logged_in_admin.get(url).json['sessions']}
    # app_and_db keeps an outer context open; isolate the anonymous request cache.
    with app.app_context():
        assert app.test_client().get(url).status_code == 403


def test_notes_display_markup_as_text(logged_in_admin):
    app = logged_in_admin.application
    with logged_in_admin.session_transaction() as browser_session:
        uid = browser_session['user_id']
    with app.app_context():
        db.session.add(Note(title='Synthetic note', content='First line\n<b>literal note</b>',
                            author_id=uid, color='#ffffff'))
        db.session.commit()
    result = logged_in_admin.get('/notes')
    assert result.status_code == 200
    assert 'First line<br>&lt;b&gt;literal note&lt;/b&gt;' in result.text
    assert '<b>literal note</b>' not in result.text


def test_no_user_input_inserted_into_inline_js_event_sources():
    base = Path(__file__).resolve().parents[1] / 'templates'
    for name in ('network_scan/scan_results.html', 'network_scan/devices_list.html'):
        html = (base / name).read_text()
        assert 'onclick="pingDevice(this.dataset.ip)"' in html
        assert "pingDevice('{{" not in html
    assert 'confirm(this.dataset.confirm)' in (base / 'auth/users.html').read_text()


def test_active_templates_do_not_load_third_party_scripts():
    import re
    base = Path(__file__).resolve().parents[1] / 'templates'
    for template in base.rglob('*.html'):
        # The retired standalone KKM tree is explicitly excluded from deployment.
        if template.is_relative_to(base / 'kkm' / 'templates'):
            continue
        text = template.read_text()
        assert not re.search(r'<script\b[^>]*\bsrc\s*=\s*["\'](?:https?:)?//', text, re.IGNORECASE), template


def test_profile_json_shape_and_component_lengths_are_bounded(logged_in_admin):
    result = logged_in_admin.post('/users/profile/full-name', json=['not an object'])
    assert result.status_code == 400
    result = logged_in_admin.post('/users/profile/full-name', json={'last_name': 'x' * 101, 'first_name': 'Test'})
    assert result.status_code == 400
    assert logged_in_admin.post('/users/profile/full-name', json={'last_name': 'Synthetic', 'first_name': 'User'}).status_code == 200
