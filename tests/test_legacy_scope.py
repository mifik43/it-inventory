"""Cross-organization regression tests exercise real route decorators."""
from datetime import date
from io import BytesIO
from pathlib import Path

import pytest
from flask import Flask, g, session
from jinja2 import ChoiceLoader, DictLoader
from PIL import Image

from models import (
    Article,
    ChecklistTask,
    KnowledgeDiagram,
    Organization,
    Script,
    Shift,
    TimeTrackingEmployee,
    User,
    WorkPattern,
    WtwareConfig,
    db,
)
from templates.auth.session_security import enforce_browser_security
from templates.checklist.checklist import bluprint_checklist_routes
from templates.knowledge.articles.articles import bluprint_articles_routes
from templates.knowledge.articles.safe_html import safe_article_html
from templates.roles.permissions import Permissions as P
from templates.scripts.script import bluprint_script_routes
from templates.shifts.shifts import bluprint_shifts_routes
from templates.time_tracking.time_tracking import (
    bluprint_time_tracking,
    save_base64_photo,
)
from templates.wtware.wtware import bluprint_wtware_routes


@pytest.fixture
def legacy_app(tmp_path):
    app = Flask('legacy-org-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', PUBLIC_ORIGIN='http://localhost',
                      SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader])
    perms = {P.checklist_read, P.checklist_manage, P.wtware_read, P.wtware_manage,
             P.scripts_read, P.scripts_manage, P.articles_read, P.articles_manage,
             P.shifts_read, P.shifts_manage, P.time_tracking_read}
    @app.before_request
    def identity():
        g._cached_user = db.session.get(User, 1)
        g._cached_permissions = perms
        session.setdefault('user_id', 1)
        session.setdefault('current_org_id', 1)
    app.before_request(enforce_browser_security)
    for bp in (bluprint_checklist_routes, bluprint_wtware_routes, bluprint_script_routes,
               bluprint_articles_routes, bluprint_shifts_routes, bluprint_time_tracking):
        app.register_blueprint(bp)
    app.add_url_rule('/', endpoint='index', view_func=lambda: '')
    app.add_url_rule('/notes', endpoint='notes.notes_list', view_func=lambda: '')
    db.init_app(app)
    with app.app_context():
        db.create_all()
        db.session.add_all([Organization(id=1, name='Office A'), Organization(id=2, name='Office B'),
                            User(id=1, username='staff-a', organization_id=1, password_hash='unused'),
                            User(id=2, username='staff-b', organization_id=2, password_hash='unused')])
        db.session.flush()
        for row_id, org, label in ((1, 1, 'own-test'), (2, 2, 'foreign-test'), (3, None, 'unassigned-test')):
            db.session.add_all([
                ChecklistTask(id=row_id, organization_id=org, stage=label, task_description=label),
                WtwareConfig(id=row_id, organization_id=org, name=label, server_ip='test.invalid'),
                Script(id=row_id, organization_id=org, name=label, filename='test.bat', content=label),
                Article(id=row_id, organization_id=org, title=label, content='<b>'+label+'</b>', author_id=1),
                KnowledgeDiagram(id=row_id, organization_id=org, title=label, data='{"nodes":[],"edges":[]}', created_by=1),
                WorkPattern(id=row_id, organization_id=org, name=label, start_date=date.today()),
                Shift(id=row_id, organization_id=org, pattern_id=row_id, shift_date=date.today(), shift_type='День'),
                TimeTrackingEmployee(id=row_id, organization_id=org, full_name=label, user_id=1 if row_id == 1 else None),
            ])
        db.session.commit()
    yield app, app.test_client(), perms
    with app.app_context():
        db.session.remove()
        db.drop_all()


def test_legacy_lists_and_guessed_ids_are_scoped(legacy_app):
    app, client, perms = legacy_app
    for route in ('/checklist', '/scripts', '/wtware', '/wtware_search?q=test', '/articles_list', '/diagrams'):
        page = client.get(route)
        assert page.status_code == 200, route
        assert 'own-test' in page.text, route
        assert 'foreign-test' not in page.text and 'unassigned-test' not in page.text, route
    assert '<b>own-test</b>' in client.get('/articles/1').text
    for path in ('/checklist/2/edit', '/view_script/2', '/download_script/2', '/view_script_results/2',
                 '/edit_script/2', '/wtware_connect/2', '/edit_wtware/2', '/download_wtware_config/2',
                 '/wtware_revisions/2', '/articles/2', '/edit_article/2', '/diagrams/2', '/diagrams/2/edit'):
        assert client.get(path).status_code == 404, path
    for path in ('/checklist/2/delete', '/delete_script/2', '/delete_wtware/2',
                 '/delete_article/2', '/diagrams/2/delete', '/shifts/patterns/2/clear',
                 '/time-tracking/employee/2/check-in'):
        assert client.post(path, headers={'Origin': 'http://localhost'}).status_code == 404, path
    with app.app_context():
        assert Shift.query.filter_by(pattern_id=2).count() == 1
        assert db.session.get(Article, 2) is not None
    with client.session_transaction() as browser:
        browser['current_org_id'] = 'all'
    assert client.get('/checklist').status_code == 403
    perms.add(P.organizations_manage_all)
    assert 'unassigned-test' in client.get('/checklist').text


def test_read_write_and_attendance_are_distinct(legacy_app):
    _, client, perms = legacy_app
    perms.discard(P.checklist_manage)
    assert client.get('/checklist').status_code == 200
    assert client.post('/checklist/1/delete', headers={'Origin':'http://localhost'}).status_code == 403
    assert client.get('/time-tracking/employee/1').status_code == 200
    app = client.application
    with app.app_context():
        db.session.add(TimeTrackingEmployee(id=4, organization_id=1, full_name='Coworker'))
        db.session.commit()
    assert client.get('/time-tracking/employee/4').status_code == 403
    assert client.post('/time-tracking/employee/4/check-in', headers={'Origin':'http://localhost'}).status_code == 403
    perms.clear()
    for path in ('/checklist','/checklist/stats','/time-tracking/','/time-tracking/kiosk',
                 '/time-tracking/records','/time-tracking/export/monthly','/time-tracking/export/monthly/pdf'):
        assert client.get(path).status_code == 403, path


def test_unsafe_article_markup_and_images(tmp_path, monkeypatch):
    malicious = '<b>Заголовок</b><div title="x" onclick="bad()">текст</div><script>alert(1)</script><img src=x onerror=bad()>'
    rendered = str(safe_article_html(malicious))
    assert '<b>Заголовок</b>' in rendered and '<div>текст</div>' in rendered
    assert '<script' not in rendered and 'onclick=' not in rendered and '<img' not in rendered
    monkeypatch.setattr('templates.time_tracking.time_tracking.UPLOAD_FOLDER', str(tmp_path))
    assert save_base64_photo('data:image/png;base64,PGh0bWw+', 'test') is None
    assert not list(tmp_path.iterdir())
    import base64
    image = BytesIO()
    Image.new('RGB', (4, 4), 'white').save(image, 'PNG')
    path = save_base64_photo('data:image/png;base64,'+base64.b64encode(image.getvalue()).decode(), 'test')
    assert path.endswith('.jpg')
    with Image.open(next(tmp_path.iterdir())) as actual:
        assert actual.format == 'JPEG'
