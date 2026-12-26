"""Editorial planning, explicit approval, organization isolation and integration safety."""
from datetime import datetime
from pathlib import Path
from uuid import uuid4

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader

from models import MarketingCampaign as Campaign
from models import MarketingContent as Content
from models import MarketingContentEvent as Event
from models import (
    ModuleSettings,
    Organization,
    Permission,
    Role,
    ScheduledPost,
    SocialPlatform,
    SocialPost,
    User,
    UserRole,
    db,
)
from templates.auth.session_security import (
    browser_csrf_token,
    credential_stamp,
    enforce_browser_security,
)
from templates.marketing.analytics_routes import analytics_bp
from templates.marketing.media_routes import media_bp
from templates.marketing.publication_routes import publication_bp
from templates.marketing.routes import marketing_bp
from templates.roles.database_roles import create_roles_tables
from templates.social.social_routes import bluprint_social_routes


@pytest.fixture
def app(tmp_path):
    app = Flask('marketing-tests', root_path=str(Path(__file__).resolve().parents[1]), instance_path=str(tmp_path))
    app.config.update(TESTING=True, SECRET_KEY='test-only', SQLALCHEMY_DATABASE_URI=f'sqlite:///{tmp_path / "marketing.sqlite"}', PUBLIC_ORIGIN='http://localhost')
    app.jinja_env.globals['browser_action_csrf'] = browser_csrf_token
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '<html><head>{% block styles %}{% endblock %}</head><body>{% block content %}{% endblock %}</body></html>'}),
        app.jinja_loader,
    ])
    app.before_request(enforce_browser_security)
    app.register_blueprint(marketing_bp)
    app.register_blueprint(publication_bp)
    app.register_blueprint(media_bp)
    app.register_blueprint(analytics_bp)
    app.register_blueprint(bluprint_social_routes)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        create_roles_tables(db.session)
        for name, rights in [('editor', ['social_manage']), ('reviewer', ['social_approve']), ('reader', ['social_read']),
                             ('none', []), ('global', ['social_manage','social_approve','social_publish','social_accounts_manage','organizations_manage_all']),
                             ('publisher',['social_publish']), ('accounts',['social_accounts_manage']),
                             ('analyst',['social_analytics']), ('metrics',['social_analytics_manage'])]:
            db.session.add(Role(name=name, permissions=Permission.query.filter(Permission.name.in_(rights)).all()))
        db.session.add_all([Organization(id=1, name='Office A'), Organization(id=2, name='Office B')])
        db.session.flush()
        for uid, org, role in [(1, 1, 'editor'), (2, 1, 'reviewer'), (3, 1, 'reader'), (4, 2, 'editor'),
                               (5, 1, 'none'), (6, None, 'global'), (7, 1, 'editor'), (8, 1, 'publisher'), (9, 1, 'accounts'), (10,1,'analyst'), (11,1,'metrics')]:
            user = User(id=uid, organization_id=org, username=f'user{uid}', password_hash='unused', is_active=uid != 7)
            db.session.add(user)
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
        state.update(user_id=uid, credential_stamp=stamp, current_org_id=org, browser_csrf_token='test-csrf')
        from auth_fixture import fixture_login
        fixture_login(client, state)
    return client


ROOT = '/social/marketing'


def post(client, route, **fields):
    return client.post(ROOT + route, data={'csrf_token': 'test-csrf', **fields})


def campaign(client, org=1, name='Summer campaign', **fields):
    return post(client, '/campaigns/new', **{'organization_id': org, 'name': name, 'goal': 'Increase visits',
                                            'request_key': str(uuid4()), **fields})


def content(client, org=1, title='Summer banner', **fields):
    return post(client, '/new', **{'organization_id': org, 'title': title, 'channel': 'vk', 'format': 'banner',
                                  'body': 'Synthetic copy', 'brief': 'Brief', 'request_key': str(uuid4()), **fields})


def state(app, content_id=1):
    with app.app_context():
        row = db.session.get(Content, content_id)
        return row.status, row.version


def action(client, version, action, content_id=1, **fields):
    return post(client, f'/{content_id}/action', version=str(version), action=action, **fields)


def test_campaign_content_approval_and_calendar(app):
    manager, reviewer, reader, outside, none = [login(app, uid, 2 if uid == 4 else 1) for uid in (1, 2, 3, 4, 5)]
    assert app.test_client().get(ROOT + '/').status_code == 401
    assert none.get(ROOT + '/').status_code == 403
    assert reader.get(ROOT + '/').status_code == 200
    assert reader.get(ROOT + '/new').status_code == 403
    assert reviewer.get(ROOT + '/new').status_code == 403
    assert campaign(manager, org=2).status_code == 403
    assert campaign(manager, starts_on='2026-07-01', ends_on='2026-06-01').status_code == 400
    assert campaign(manager, starts_on='2026-06-01', ends_on='2026-07-01').status_code == 302
    assert campaign(manager).status_code == 409
    assert campaign(outside, org=2, name='Outside campaign').status_code == 302
    assert content(manager, campaign_id=2).status_code == 403
    assert content(manager, assignee_id=4).status_code == 403
    assert content(manager, assignee_id=7).status_code == 403
    assert content(manager, asset_url='javascript:alert(1)').status_code == 400
    assert content(manager, csrf_token='bad').status_code == 403
    assert content(manager, campaign_id=1, assignee_id=1, due_on='2026-06-01',
                   planned_at='2026-06-14T12:30', asset_url='https://example.test/asset').status_code == 302
    assert state(app) == ('draft', 1)
    assert 'Summer banner' in reader.get(ROOT + '/').text
    assert 'Summer banner' not in outside.get(ROOT + '/').text
    assert outside.get(ROOT + '/1').status_code == 404
    assert outside.get(ROOT + '/?campaign_id=1').status_code == 404
    assert outside.post(ROOT + '/1/action', data={'csrf_token': 'test-csrf','version': 1,'action':'submit'}).status_code == 404
    assert 'Summer banner' in manager.get(ROOT + '/?view=calendar&month=2026-06').text
    assert 'Summer banner' in manager.get(ROOT + '/?view=list&q=Summer&owner=mine').text
    assert 'Summer banner' not in manager.get(ROOT + '/?view=list&q=Other').text
    assert 'Summer banner' in manager.get(ROOT + '/?view=list&overdue=1').text
    assert action(reader, 1, 'submit').status_code == 403
    assert action(manager, 1, 'submit').status_code == 302
    assert action(manager, 2, 'approve').status_code == 403
    assert action(reviewer, 2, 'revise').status_code == 400
    assert action(reviewer, 2, 'revise', note='Adjust headline').status_code == 302
    assert state(app) == ('revision', 3)
    assert post(manager, '/1/edit', version=3, title='Updated banner', body='Approved candidate', channel='vk',
                format='banner', campaign_id=1, assignee_id=1, due_on='2026-06-10').status_code == 302
    assert action(manager, 3, 'submit').status_code == 409
    assert action(manager, 4, 'submit').status_code == 302
    assert action(reviewer, 5, 'approve', note='OK').status_code == 302
    assert post(manager, '/1/edit', version=6, title='New text').status_code == 409
    assert post(manager, '/campaigns/1/archive', version=1).status_code == 409
    assert action(manager, 6, 'plan', planned_at='2026-06-20T14:00').status_code == 302
    assert action(manager, 7, 'reschedule', planned_at='2026-06-21T15:00').status_code == 302
    assert action(manager, 8, 'publish', note='').status_code == 400
    assert action(manager, 8, 'publish', note='Already placed', publication_url='https://example.test/published').status_code == 302
    assert state(app) == ('published', 9)
    assert 'Already placed' in reader.get(ROOT + '/1').text
    assert post(manager, '/campaigns/1/archive', version=1).status_code == 302
    assert content(manager, campaign_id=1).status_code == 403
    assert 'Summer campaign' in manager.get(ROOT + '/campaigns?archived=1').text
    assert 'Outside campaign' not in manager.get(ROOT + '/campaigns?archived=1').text
    with app.app_context():
        assert Event.query.filter_by(content_id=1).count() == 9
        assert Campaign.query.filter_by(id=1).one().archived
        assert not ScheduledPost.query.count() and not SocialPost.query.count()  # No external publishing.
    admin = login(app, 6, 'all')
    assert admin.get(ROOT + '/?org=1').status_code == 200
    assert admin.get(ROOT + '/campaigns?archived=1').status_code == 200
    with app.app_context():
        db.session.add(ModuleSettings(module_key='social', display_name='Social', is_enabled=False))
        db.session.commit()
    assert manager.get(ROOT + '/').status_code == 404
    assert manager.get('/social/history').status_code == 404


def test_legacy_read_filters_and_secrets(app):
    time = datetime(2026, 6, 1, 12)
    with app.app_context():
        db.session.add_all([
            SocialPost(user_id=3, content='First synthetic', platforms='["vk"]', status='published', published_at=time,
                       results='{"vk":{"success":false,"error":"SECRET_VALUE"}}'),
            SocialPost(user_id=3, content='Second synthetic', platforms='["telegram"]', status='failed', published_at=time),
            SocialPost(user_id=1, content='Other user', platforms='["vk"]', status='published', published_at=time),
            SocialPlatform(user_id=1, platform_type='vk', platform_name='Synthetic platform', api_key='SECRET_VALUE'),
            ScheduledPost(user_id=1, source_type='note', source_id=1, platforms='["vk"]', scheduled_time=time, status='scheduled'),
        ])
        db.session.commit()
    reader, manager, none = login(app, 3), login(app, 1), login(app, 5)
    body = reader.get('/social/history?platform=vk&status=published&date_from=2026-06-01&date_to=2026-06-01').text
    assert 'First synthetic' in body and 'Second synthetic' not in body and 'Other user' not in body
    assert 'SECRET_VALUE' not in body and 'Настройки платформ' not in body
    assert none.get('/social/history').status_code == 403
    assert reader.get('/social/platforms').status_code == 403
    assert 'SECRET_VALUE' not in manager.get('/social/platforms/1/edit').text
    assert manager.post('/social/platforms/1/edit', data={'csrf_token':'test-csrf','platform_name':'Synthetic updated','platform_type':'vk'}).status_code == 302
    assert manager.post('/social/cancel_scheduled/1', data={'csrf_token':'test-csrf'}).status_code == 302
    assert manager.post('/social/cancel_scheduled/1', data={'csrf_token':'test-csrf'}).status_code == 409
    assert 'Отменено' in manager.get('/social/scheduled?status=cancelled').text
    assert 'Нет запланированных публикаций' in manager.get('/social/scheduled?status=scheduled').text
    with app.app_context():
        assert db.session.get(SocialPlatform,1).api_key == 'SECRET_VALUE'
        assert db.session.get(ScheduledPost,1).status == 'cancelled'
