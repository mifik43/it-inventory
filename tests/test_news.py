from pathlib import Path

import pytest
from flask import Flask, request
from jinja2 import ChoiceLoader, DictLoader

from models import (
    AuditEvent,
    ModuleSettings,
    NewsPost,
    Organization,
    Permission,
    Role,
    User,
    UserRole,
    db,
)
from templates.activity.audit import audit_bp
from templates.auth.session_security import credential_stamp, enforce_browser_security
from templates.base.module_registry import is_blueprint_enabled
from templates.base.navigation import create_main_menu
from templates.news.routes import news_bp
from templates.roles.database_roles import create_roles_tables


@pytest.fixture
def app(tmp_path):
    app = Flask('news-test', root_path=str(Path(__file__).resolve().parents[1]), instance_path=str(tmp_path))
    app.config.update(TESTING=True, SECRET_KEY='news-test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block title %}{% endblock %}{% block content %}{% endblock %}'}),
        app.jinja_loader,
    ])
    app.register_blueprint(news_bp)
    app.register_blueprint(audit_bp)
    app.before_request(enforce_browser_security)
    db.init_app(app)

    @app.get('/menu-test')
    def menu():
        return create_main_menu().draw(request.endpoint)

    with app.app_context():
        db.create_all()
        create_roles_tables(db.session)
        for name, rights in [
            ('employee', []), ('local_editor', ['news_manage']), ('global_editor', ['news_publish_global']),
            ('parent_editor', ['news_manage', 'organizations_manage_children']),
        ]:
            db.session.add(Role(name=name, permissions=Permission.query.filter(Permission.name.in_(rights)).all()))
        db.session.add_all([
            Organization(id=1, name='OfficeOne'), Organization(id=2, name='OfficeTwo'),
            Organization(id=3, name='ChildOffice', parent_id=1),
        ])
        db.session.flush()
        for uid, org, role in [(1, 1, 'employee'), (2, 1, 'local_editor'), (3, 2, 'employee'),
                               (4, 2, 'local_editor'), (5, 1, 'global_editor'), (6, None, 'SuperAdmin'),
                               (7, 1, 'parent_editor'), (8, 3, 'employee'), (9, None, 'employee'),
                               (10, 1, 'Reader')]:
            db.session.add(User(id=uid, organization_id=org, username=f'user{uid}', password_hash='unused'))
            db.session.add(UserRole(user_id=uid, role_id=Role.query.filter_by(name=role).one().id))
        db.session.commit()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


def login(app, uid, org=1):
    client = app.test_client()
    client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
    with app.app_context():
        stamp = credential_stamp(db.session.get(User, uid))
    with client.session_transaction() as state:
        state.update(user_id=uid, current_org_id=org, credential_stamp=stamp, browser_csrf_token='test-csrf')
        from auth_fixture import fixture_login
        fixture_login(client, state)
    return client


def create(client, **values):
    return client.post('/news/new', data={
        'audience': '1', 'title': 'Office announcement', 'body': 'Office text',
        'action': 'publish', 'csrf_token': 'test-csrf', **values,
    })


def edit(client, path, **values):
    return client.post(path+'/edit', data={
        'title': 'Office announcement', 'body': 'Office text',
        'action': 'publish', 'version': 1, 'csrf_token': 'test-csrf', **values,
    })


def test_local_and_global_feeds_and_read_scope(app):
    local = login(app, 2)
    global_editor = login(app, 5)
    site_news = create(local).location
    other_news = create(login(app, 4, 2), audience='2', title='Other office announcement').location
    common_news = create(global_editor, audience='global', title='Global announcement').location
    assert site_news and other_news and common_news
    one = login(app, 1)
    two = login(app, 3, 2)
    for client, own, hidden in ((one, site_news, other_news), (two, other_news, site_news)):
        assert client.get(own).status_code == 200
        assert client.get(common_news).status_code == 200
        assert client.get(hidden).status_code == 404
        assert 'Global announcement' in client.get('/news/').text
        assert 'Global announcement' not in client.get('/news/?feed=local').text
        assert 'Global announcement' in client.get('/news/?feed=global').text
        assert 'Office announcement' not in client.get('/news/?feed=global').text
    assert 'Other office announcement' not in one.get('/news/?q=Other').text
    assert 'Office announcement' not in login(app, 9, None).get('/news/').text
    assert 'Global announcement' in login(app, 9, None).get('/news/').text
    assert 'Other office announcement' in login(app, 6, 'all').get('/news/').text
    assert login(app, 6, 2).get(site_news).status_code == 404
    assert login(app, 1, 'all').get('/news/').status_code == 403
    assert app.test_client().get('/news/').status_code == 401
    assert app.test_client().get(common_news).status_code == 401


def test_publish_rights_and_drafts(app):
    reader, editor, global_editor = login(app, 1), login(app, 2), login(app, 5)
    assert reader.get('/news/new').status_code == 403
    assert reader.get('/news/?feed=drafts').status_code == 403
    assert create(reader).status_code == 403
    assert create(editor, audience='global').status_code == 403
    assert create(editor, audience='2').status_code == 403
    assert create(editor, audience='').status_code == 403
    assert create(global_editor).status_code == 403
    local_draft = create(editor, action='draft', title='Private draft').location
    global_draft = create(global_editor, audience='global', action='draft', title='Global draft').location
    assert local_draft and global_draft
    assert reader.get(local_draft).status_code == 404
    assert reader.get(global_draft).status_code == 404
    assert global_editor.get(local_draft).status_code == 404
    assert editor.get(global_draft).status_code == 404
    assert 'Private draft' in editor.get('/news/?feed=drafts').text
    assert 'Private draft' not in editor.get('/news/').text
    assert 'Global draft' in global_editor.get('/news/?feed=drafts').text
    assert edit(editor, global_draft).status_code == 404
    assert edit(global_editor, local_draft).status_code == 404
    assert edit(reader, local_draft).status_code == 403
    assert edit(editor, local_draft, audience='global').status_code == 400
    assert edit(editor, local_draft, title='Published local', pinned='1').status_code == 302
    assert 'Published local' in reader.get('/news/').text
    assert edit(editor, local_draft, title='Stale update').status_code == 409
    # Withdrawal clears the pin and hides the post again, without deleting it.
    assert edit(editor, local_draft, action='draft', version=2, pinned='1').status_code == 302
    assert reader.get(local_draft).status_code == 404
    with app.app_context():
        post = db.session.get(NewsPost, int(local_draft.split('/')[-1]))
        assert post.published_at is None and not post.pinned and post.version == 3
        assert post.organization_id == 1
        assert {event.action for event in AuditEvent.query.filter_by(resource='news_posts', record_id=post.id)} == {'create', 'update'}


def test_pins_search_text_csrf_and_module(app):
    editor = login(app, 2)
    path = create(editor, title='Pinned <script>x()</script>', body='<img src=x onerror=alert(1)>\nParagraph', pinned='1').location
    assert create(editor, title='Later announcement').status_code == 302
    reader = login(app, 1)
    html = reader.get('/news/').text
    assert html.index('Pinned') < html.index('Later announcement')
    rendered = reader.get(path).text
    assert '<script>x()</script>' not in rendered and '&lt;script&gt;' in rendered
    assert '<img src=x' not in rendered and '&lt;img' in rendered
    assert 'Pinned' in reader.get('/news/?q=Paragraph').text
    assert 'Pinned' not in reader.get('/news/?q=%25').text
    assert create(editor, title='x'*201).status_code == 400
    assert create(editor, body='').status_code == 400
    assert create(editor, csrf_token='').status_code == 400
    assert editor.post('/news/new', headers={'Origin': 'http://evil.example'}, data={
        'audience': '1', 'title': 'Bad', 'body': 'Bad', 'action': 'publish', 'csrf_token': 'test-csrf',
    }).status_code == 403
    assert 'Новости' in reader.get('/menu-test').text
    with app.app_context():
        assert is_blueprint_enabled('news')
        db.session.add(ModuleSettings(module_key='news', display_name='News', is_enabled=False))
        db.session.commit()
    assert reader.get(path).status_code == editor.get('/news/new').status_code == 404
    assert 'Корпоративные новости' not in reader.get('/menu-test').text
    assert '/news/' not in reader.get('/menu-test').text


def test_child_scope_and_permission_seeding_not_regranted(app):
    parent = login(app, 7, 3)
    path = create(parent, audience='3', title='Child announcement').location
    assert path
    assert login(app, 8, 3).get(path).status_code == 200
    assert login(app, 1).get(path).status_code == 404
    assert login(app, 7, 1).get(path).status_code == 404
    assert create(parent, audience='1').status_code == 403
    with app.app_context():
        reader = Role.query.filter_by(name='Reader').one()
        admin = Role.query.filter_by(name='SuperAdmin').one()
        assert 'news_manage' not in {p.name for p in reader.permissions}
        assert 'news_publish_global' not in {p.name for p in reader.permissions}
        permission = Permission.query.filter_by(name='news_publish_global').one()
        assert permission in admin.permissions
        admin.permissions.remove(permission)
        db.session.commit()
        create_roles_tables(db.session)
        assert permission not in admin.permissions
    assert create(login(app, 6, 'all'), audience='global').status_code == 403


def test_upgrade_only_seeds_news_permissions_on_first_creation(app):
    with app.app_context():
        # Simulate upgrading earlier roles rather than bootstrapping fresh roles.
        for name in ('news_manage', 'news_publish_global'):
            permission = Permission.query.filter_by(name=name).one()
            for role in Role.query.all():
                if permission in role.permissions:
                    role.permissions.remove(permission)
            db.session.delete(permission)
        db.session.commit()
        create_roles_tables(db.session)
        admin = Role.query.filter_by(name='SuperAdmin').one()
        assert {'news_manage', 'news_publish_global'} <= {p.name for p in admin.permissions}
        other = Role.query.filter_by(name='Reader').one()
        assert not {'news_manage', 'news_publish_global'}.intersection({p.name for p in other.permissions})


def test_news_full_application(logged_in_admin):
    """The deployed app registers navigation, CSRF, module and routes together."""
    client = logged_in_admin
    response = client.get('/news/new')
    assert response.status_code == 200 and 'Все организации' in response.text
    with client.session_transaction() as state:
        csrf = state['browser_csrf_token']
    response = create(client, audience='global', title='Full app announcement', csrf_token=csrf)
    assert response.status_code == 302
    assert 'Full app announcement' in client.get(response.location).text
    dashboard = client.get('/')
    assert dashboard.status_code == 200 and 'Full app announcement' in dashboard.text
    with client.application.app_context():
        assert db.session.get(NewsPost, int(response.location.split('/')[-1])).organization_id is None
