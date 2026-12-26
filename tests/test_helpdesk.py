from datetime import datetime, timedelta
from io import BytesIO
from pathlib import Path

import pytest
from flask import Flask, abort, request
from jinja2 import ChoiceLoader, DictLoader

from models import (Article, Device, ModuleSettings, Organization, Permission, Role, SITE_LINKS,
                    Site, Ticket, TicketAttachment, TicketEvent, TicketNotification, User, UserRole, db)
from templates.auth.session_security import credential_stamp, enforce_browser_security
from templates.base.module_registry import is_blueprint_enabled
from templates.devices.devices import bluprint_devices_routes
from templates.helpdesk.routes import helpdesk_bp
from templates.knowledge.articles.articles import bluprint_articles_routes
from templates.roles.database_roles import create_roles_tables
from templates.search.routes import search_bp
from templates.sites.routes import sites_bp


@pytest.fixture
def app(tmp_path):
    app = Flask('helpdesk-tests', root_path=str(Path(__file__).resolve().parents[1]), instance_path=str(tmp_path))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI=f'sqlite:///{tmp_path / "helpdesk.sqlite"}')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{{ unread_tickets }}{% block content %}{% endblock %}'}), app.jinja_loader,
    ])
    for bp in (helpdesk_bp, sites_bp, search_bp, bluprint_articles_routes, bluprint_devices_routes):
        app.register_blueprint(bp)
    app.before_request(enforce_browser_security)

    @app.before_request
    def modules():
        if not is_blueprint_enabled(request.blueprint):
            abort(404)

    db.init_app(app)
    with app.app_context():
        db.create_all()
        create_roles_tables(db.session)
        for name, rights in [
            ('support', ['helpdesk_manage', 'articles_manage', 'sites_read', 'devices_read']),
            ('employee', ['helpdesk_submit', 'sites_read', 'devices_read']),
            ('parent', ['helpdesk_manage', 'organizations_manage_children']),
        ]:
            db.session.add(Role(name=name, permissions=Permission.query.filter(Permission.name.in_(rights)).all()))
        db.session.add_all([
            Organization(id=1, name='Org1'), Organization(id=2, name='Org2'), Organization(id=3, name='Org3', parent_id=1),
            Site(id=1, organization_id=1, name='Site1'), Site(id=2, organization_id=2, name='Site2'),
            Device(id=1, organization_id=1, name='PC1', type='pc', location='office'),
            Device(id=2, organization_id=2, name='PC2', type='pc', location='office'),
            Device(id=3, organization_id=1, name='PC3', type='pc', location='office'),
        ])
        db.session.flush()
        db.session.execute(SITE_LINKS['devices'].insert().values(site_id=1, resource_id=1))
        for uid, org, role in [(1, 1, 'employee'), (2, 1, 'support'), (3, 1, 'employee'), (4, 2, 'support'),
                               (5, 1, 'Reader'), (6, 1, 'support'), (7, None, 'SuperAdmin'),
                               (8, 1, 'parent'), (9, 3, 'employee')]:
            db.session.add(User(id=uid, organization_id=org, username=f'user{uid}', password_hash='unused', is_active=uid != 6))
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
        state.update(user_id=uid, current_org_id=org, credential_stamp=stamp)
        from auth_fixture import fixture_login
        fixture_login(client, state)
    return client


def submit(client, **values):
    return client.post('/helpdesk/new', data={
        'organization_id': 1, 'title': 'Broken monitor', 'description': 'No image', 'priority': 'high', **values,
    })


def test_workflow_sla_and_notifications(app):
    owner, staff = login(app, 1), login(app, 2)
    result = submit(owner, site_id=1, device_id=1, contact='123', attachments=(BytesIO(b'file'), 'Отчёт.txt'))
    assert result.status_code == 302
    path = result.location
    body = staff.get(path).text
    assert 'PC1' in body and 'Site1' in body and 'Отчёт.txt' in body
    assert 'user4' not in body and 'user6' not in body
    assert 'Broken monitor' in staff.get('/sites/1').text
    assert 'Broken monitor' in staff.get('/helpdesk/?view=free').text
    assert 'Broken monitor' in staff.get('/helpdesk/?view=unread').text
    assert 'Broken monitor' in owner.get('/search/?q=%231').text
    with app.app_context():
        ticket = Ticket.query.one()
        assert ticket.response_due_at - ticket.created_at == timedelta(hours=1)
        assert {n.user_id for n in TicketNotification.query.all()} == {2, 7, 8}
    assert staff.post(path, data=dict(version=1, assignee_id=2, status='in_progress')).status_code == 302
    assert 'Broken monitor' not in staff.get('/helpdesk/?view=unread').text
    assert 'Broken monitor' in staff.get('/helpdesk/?view=mine').text
    assert owner.post(path, data=dict(version=1, comment='Stale')).status_code == 409
    assert owner.post(path, data=dict(version=2, comment='More details')).status_code == 302
    with app.app_context():
        ticket = Ticket.query.one()
        assert ticket.first_response_at is None
        ticket.response_due_at = datetime.utcnow() - timedelta(minutes=5)
        db.session.commit()
    assert 'Broken monitor' in staff.get('/helpdesk/?view=overdue').text
    assert staff.post(path, data=dict(version=3, status='waiting', comment='Which input?', minutes=15)).status_code == 302
    assert 'Broken monitor' not in staff.get('/helpdesk/?view=overdue').text
    assert 'Ответ с опозданием' in owner.get(path).text
    assert owner.post(path+'/read', data=dict(version=4)).status_code == 302
    assert 'Broken monitor' not in owner.get('/helpdesk/?view=unread').text
    assert staff.post(path, data=dict(version=4, status='resolved')).status_code == 400
    assert staff.post(path, data=dict(version=4, status='resolved', resolution='Replace cable', minutes=10)).status_code == 302
    assert 'Broken monitor' not in staff.get('/sites/1').text
    assert 'Replace cable' in owner.get(path).text
    assert 'Replace cable' in staff.get('/add_article?ticket_id=1').text
    assert owner.post(path, data=dict(version=5, status='in_progress', comment='Still broken')).status_code == 302
    assert 'Replace cable' in owner.get(path).text
    assert staff.get('/add_article?ticket_id=1').status_code == 404
    assert staff.post(path, data=dict(version=6, status='resolved', resolution='New display')).status_code == 302
    assert owner.post(path, data=dict(version=7, status='closed')).status_code == 302
    assert owner.post(path, data=dict(version=8, comment='Too late')).status_code == 409
    with app.app_context():
        ticket = Ticket.query.one()
        assert ticket.status == 'closed' and ticket.resolution == 'New display'
        assert ticket.first_response_at == db.session.get(TicketEvent, 4).created_at
        assert ticket.spent_minutes == 25 and ticket.closed_at
        assert Article.query.count() == 0


def test_access_checks_apply_to_files_search_and_sites(app):
    owner = login(app, 1)
    path = submit(owner, site_id=1, attachments=(BytesIO(b'private'), '../test.log')).location
    file_path = path+'/files/1'
    assert app.test_client().get(path).status_code == 403
    assert login(app, 5).get(path).status_code == 403
    assert login(app, 1, 'all').get(path).status_code == 403
    for client in (login(app, 3), login(app, 4, 2), login(app, 7, 2)):
        assert client.get(path).status_code == 404
        assert client.get(file_path).status_code == 404
        assert client.post(path, data=dict(version=1, comment='Bad')).status_code == 404
        assert 'Broken monitor' not in client.get('/helpdesk/').text
        assert 'Broken monitor' not in client.get('/search/?q=Broken').text
    assert 'Broken monitor' not in login(app, 3).get('/sites/1').text
    result = login(app, 7, 'all').get(file_path)
    assert result.data == b'private' and 'attachment' in result.headers['Content-Disposition']
    assert login(app, 2).get('/helpdesk/2/files/1').status_code == 404
    assert owner.post(path, data=dict(version=1, assignee_id=2)).status_code == 403
    assert owner.post(path, data=dict(version=1, status='closed')).status_code == 403
    assert owner.post(path, data=dict(version=1, minutes=5)).status_code == 403
    for uid in (1, 4, 6):
        assert login(app, 2).post(path, data=dict(version=1, assignee_id=uid)).status_code == 404
    with app.app_context():
        db.session.add(ModuleSettings(module_key='helpdesk', display_name='HelpDesk', is_enabled=False))
        db.session.commit()
    assert owner.get(path).status_code == owner.get(file_path).status_code == 404
    assert 'Broken monitor' not in owner.get('/sites/1').text
    assert 'Broken monitor' not in owner.get('/search/?q=Broken').text


def test_validate_links_and_rollback_invalid_files(app, tmp_path):
    owner = login(app, 1)
    assert submit(owner, organization_id=2).status_code == 403
    assert submit(owner, site_id=2).status_code == 404
    assert submit(owner, device_id=2).status_code == 404
    assert submit(owner, site_id=1, device_id=3).status_code == 404
    assert submit(owner, attachments=[(BytesIO(b'abc'), 'good.log'), (BytesIO(b'bad'), 'bad.html')]).status_code == 200
    assert not list((tmp_path / 'helpdesk').iterdir())
    with app.app_context():
        assert Ticket.query.count() == TicketEvent.query.count() == TicketAttachment.query.count() == 0
        db.session.get(Site, 1).archived = True
        db.session.commit()
    assert submit(owner, site_id=1).status_code == 409
    assert submit(owner).status_code == 302
    staff = login(app, 2)
    assert staff.post('/helpdesk/1', data=dict(version=1, status='waiting')).status_code == 400
    assert staff.post('/helpdesk/1', data=dict(version=1, minutes=-10)).status_code == 400
    assert staff.post('/helpdesk/1', data=dict(version=1, comment='<b>X</b>')).status_code == 302
    assert '&lt;b&gt;X&lt;/b&gt;' in owner.get('/helpdesk/1').text


def test_child_scope_and_disabled_source_modules(app):
    child = login(app, 9, 3)
    path = submit(child, organization_id=3).location
    assert login(app, 8, 3).get(path).status_code == 200
    assert login(app, 8, 1).get(path).status_code == 404
    assert login(app, 2, 3).get(path).status_code == 403
    assert login(app, 7, 'all').post(path, data=dict(version=1, assignee_id=8)).status_code == 302
    owner = login(app, 1)
    path = submit(owner, site_id=1, device_id=1).location
    with app.app_context():
        for key in ('sites', 'devices'):
            db.session.add(ModuleSettings(module_key=key, display_name=key, is_enabled=False))
        db.session.commit()
    body = owner.get(path).text
    assert 'Site1' not in body and 'PC1' not in body
    assert submit(owner, site_id=1).status_code == 403
    assert submit(owner, device_id=1).status_code == 404


def test_priority_waiting_customer_reply_and_read_boundary(app):
    owner, staff = login(app, 1), login(app, 2)
    path = submit(owner).location
    assert 'Взять в работу' in staff.get(path).text
    response = staff.post(path, data=dict(version=1, priority='critical', status='in_progress', assignee_id=2))
    assert response.status_code == 302
    with app.app_context():
        ticket = Ticket.query.one()
        assert ticket.response_due_at == ticket.created_at + timedelta(minutes=15)
        assert not ticket.first_response_at
    assert staff.post(path, data=dict(version=2, status='waiting', comment='Which room?')).status_code == 302
    assert owner.post(path+'/read', data=dict(version=2)).status_code == 302
    assert 'Broken monitor' in owner.get('/helpdesk/?view=unread').text
    assert owner.post(path, data=dict(version=3, comment='Office 101')).status_code == 302
    assert 'Broken monitor' in staff.get('/helpdesk/?view=unread&status=in_progress').text
    assert staff.post(path, data=dict(version=4, priority='low')).status_code == 302
    with app.app_context():
        ticket = Ticket.query.one()
        assert ticket.response_due_at == ticket.created_at + timedelta(minutes=15)
        assert ticket.first_response_at == db.session.get(TicketEvent, 3).created_at


def test_solution_article_requires_visible_ticket_and_manual_publication(app):
    owner, staff = login(app, 1), login(app, 2)
    path = submit(owner, contact='privatecontact@example.org').location
    solution = 'Replace <part>'
    assert staff.post(path, data=dict(version=1, status='resolved', resolution=solution)).status_code == 302
    article_url = '/add_article?ticket_id=1'
    assert login(app, 4, 2).get(article_url).status_code == 404
    assert owner.get(article_url).status_code == 403
    html = staff.get(article_url).text
    assert 'Replace &lt;part&gt;' in html and 'privatecontact' not in html and 'No image' not in html
    assert staff.post(article_url, data=dict(title='Monitor', content=solution)).status_code == 302
    with app.app_context():
        article = Article.query.one()
        assert not article.is_published and article.content == 'Replace &lt;part&gt;'
    assert login(app, 5).get('/articles/1').status_code == 404


def test_limits_do_not_commit_partial_changes(app, tmp_path, monkeypatch):
    path = submit(login(app, 1)).location
    staff = login(app, 2)
    monkeypatch.setattr('templates.helpdesk.files.MAX_BYTES', 4)
    for files in [[(BytesIO(b'large'), 'large.txt')], [(BytesIO(), 'empty.pdf')],
                  [(BytesIO(b'abc'), f'{i}.log') for i in range(6)]]:
        response = staff.post(path, data=dict(version=1, comment='Answer', minutes=30, attachments=files))
        assert response.status_code == 400
    assert not list((tmp_path / 'helpdesk').iterdir())
    with app.app_context():
        ticket = Ticket.query.one()
        assert not ticket.first_response_at and ticket.spent_minutes == 0
        assert TicketEvent.query.count() == 1
        assert not TicketAttachment.query.count()
