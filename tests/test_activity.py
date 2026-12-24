from datetime import datetime, timedelta

import pytest

from models import (AuditEvent, Device, Document, DocumentNotification, ModuleSettings,
                    Todo, Ticket, TicketEvent, TicketNotification, VaultReadEvent, db)
from templates.activity.audit import audit_bp
from templates.activity.notifications import notifications_bp
from templates.documents.documents import bluprint_documents
from tests.test_sites import app, login


@pytest.fixture
def admin(app):
    for bp in (audit_bp, notifications_bp, bluprint_documents):
        app.register_blueprint(bp)
    return login(app)


def test_scoped_audit(app, admin):
    assert login(app, 3).get('/audit/').status_code == 403
    assert admin.post('/sites/new', data=dict(name='Secret branch', organization_id=1)).status_code == 302
    assert admin.post('/sites/new', data=dict(name='Forbidden', organization_id=2)).status_code == 403
    assert 'Создание' in admin.get('/audit/').text
    with app.app_context():
        row = AuditEvent.query.one()
        assert (row.actor, row.resource, row.action) == ('user1', 'inventory_sites', 'create')
        assert 'Secret branch' not in str(vars(row))
        row.created_at = datetime(2026, 12, 22, 21)
        db.session.commit()
    match = '/audit/?actor=user1&resource=inventory_sites&action=create&record=3&start=2026-12-23&end=2026-12-23'
    assert 'Найдено событий · 1' in admin.get(match).text
    assert 'Найдено событий · 0' in login(app, org=2).get(match).text
    assert 'Найдено событий · 0' in admin.get('/audit/?end=2026-12-22').text
    assert admin.get('/audit/?start=oops').status_code == 400


def test_audit_rollback_and_secret(app, admin):
    @app.post('/rollback')
    def cancel():
        db.session.get(Device, 1).name = 'Rolled back'
        db.session.flush()
        assert AuditEvent.query.count() == 1
        db.session.rollback()
        return ''

    @app.post('/secret')
    def issue():
        db.session.add(VaultReadEvent(user_id=1, entry_id=1))
        db.session.commit()
        return ''

    assert admin.post('/rollback').status_code == 200
    assert admin.post('/secret').status_code == 200
    with app.app_context():
        row = AuditEvent.query.one()
        assert (row.action, row.record_id, row.organization_id) == ('reveal', 1, 1)
    page = admin.get('/audit/').text
    assert 'login-secret' not in page and 'vault-secret' not in page


def test_notification_center(app, admin):
    with app.app_context():
        now = datetime.utcnow()
        for oid in (1, 2):
            db.session.get(Todo, oid).due_date = now.date() - timedelta(days=2)
            db.session.add_all([
                Document(id=oid, title=f'Document{oid}', author_id=1, organization_id=oid),
                DocumentNotification(id=oid, document_id=oid, user_id=1, message=f'Notice{oid}', created_at=now),
                Ticket(id=oid, title=f'Ticket{oid}', description='details', organization_id=oid,
                       requester_id=1, priority='normal', created_at=now, updated_at=now, response_due_at=now),
                TicketEvent(id=oid, ticket_id=oid, created_at=now + timedelta(seconds=1)),
                TicketNotification(event_id=oid, user_id=1),
            ])
        db.session.add(DocumentNotification(document_id=1, user_id=3, message='ReaderOnly'))
        db.session.commit()
    page = admin.get('/notifications/').text
    assert 'Ticket1' in page and 'Notice1' in page and page.index('Ticket1') < page.index('Notice1')
    assert all(value not in page for value in ('ReaderOnly', 'Notice2', 'Ticket2'))
    assert admin.post('/documents/notifications/1/read').status_code == 302
    assert 'Notice1' not in admin.get('/notifications/').text
    with app.app_context():
        db.session.add(ModuleSettings(module_key='documents', display_name='Документы', is_enabled=False))
        db.session.commit()
    assert 'ReaderOnly' not in login(app, 3).get('/notifications/').text
    assert admin.post('/helpdesk/1/read', data={'version': '1'}).status_code == 302
    page = admin.get('/notifications/').text
    assert 'Ticket1' not in page
    assert 'Issue1' in page and 'Issue2' not in page


def test_activity_pages_in_full_app(logged_in_admin):
    for path in ('/notifications/', '/audit/'):
        response = logged_in_admin.get(path)
        assert response.status_code == 200
        assert 'Центр уведомлений' in response.text and 'Журнал действий' in response.text
    with logged_in_admin.application.app_context():
        assert AuditEvent.query.filter_by(action='login').count() == 1
