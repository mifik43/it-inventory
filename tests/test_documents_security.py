"""Synthetic two-organization regressions through the document HTTP routes."""
from io import BytesIO
from pathlib import Path

import pytest
from flask import Flask
from jinja2 import ChoiceLoader, DictLoader

from models import (
    Document,
    DocumentApprovalRoute,
    DocumentApprovalStep,
    DocumentCategory,
    DocumentComment,
    DocumentNotification,
    DocumentRouteTemplate,
    DocumentVersion,
    Organization,
    Permission,
    Role,
    User,
    UserRole,
    db,
)
from templates.auth.session_security import credential_stamp, enforce_browser_security
from templates.documents.documents import bluprint_documents
from templates.roles.database_roles import create_roles_tables


@pytest.fixture
def app(tmp_path):
    app = Flask('documents-test', root_path=str(Path(__file__).resolve().parents[1]), instance_path=str(tmp_path))
    app.config.update(TESTING=True, SECRET_KEY='docs-test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '{% block title %}{% endblock %}{% block content %}{% endblock %}'}), app.jinja_loader])
    app.register_blueprint(bluprint_documents)
    app.before_request(enforce_browser_security)
    db.init_app(app)
    with app.app_context():
        db.create_all()
        create_roles_tables(db.session)
        roles = [('doc-manager', ['documents_manage']), ('doc-reader', ['documents_read']),
                 ('doc-approver', ['documents_approve']), ('no-docs', ['notes_read'])]
        for name, rights in roles:
            db.session.add(Role(name=name, permissions=Permission.query.filter(Permission.name.in_(rights)).all()))
        db.session.add_all([Organization(id=1, name='OfficeOne'), Organization(id=2, name='OfficeTwo')])
        db.session.flush()
        for uid, org, role in [(1, 1, 'doc-manager'), (2, 1, 'doc-approver'), (3, 1, 'doc-approver'),
                               (4, 2, 'doc-manager'), (5, 2, 'doc-approver'), (6, 1, 'no-docs'),
                               (7, 1, 'doc-reader'), (8, None, 'SuperAdmin')]:
            db.session.add(User(id=uid, organization_id=org, username=f'user{uid}', password_hash='unused'))
            db.session.add(UserRole(user_id=uid, role_id=Role.query.filter_by(name=role).one().id))
        db.session.add_all([DocumentCategory(id=1, name='LocalCategory', organization_id=1),
                            DocumentCategory(id=2, name='ForeignCategory', organization_id=2)])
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
        state.update(user_id=uid, current_org_id=org, credential_stamp=stamp, browser_csrf_token='test-csrf', role='superadmin')
        from auth_fixture import fixture_login
        fixture_login(client, state)
    return client


def create(client, org=1, **values):
    return client.post('/documents/create', data={'title': 'Local document', 'organization_id': org,
        'file': (BytesIO(b'fixture only'), 'example.txt'), 'csrf_token': 'test-csrf', **values})


def doc_id(response):
    assert response.status_code == 302 and '/view/' in response.location
    return int(response.location.rsplit('/', 1)[1])


def route_ids(app, doc):
    with app.app_context():
        route = DocumentApprovalRoute.query.filter_by(document_id=doc, status='active').one()
        return [s.id for s in route.steps.all()]


def test_read_permission_scope_and_attachment(app):
    manager = login(app, 1)
    local = doc_id(create(manager))
    foreign = doc_id(create(login(app, 4, 2), org=2, title='Foreign confidential'))
    with app.app_context():
        local_ver = DocumentVersion.query.filter_by(document_id=local).one().id
        foreign_ver = DocumentVersion.query.filter_by(document_id=foreign).one().id
        db.session.add(DocumentNotification(user_id=7, document_id=foreign, message='Foreign notice'))
        db.session.commit()
    no_docs = login(app, 6)
    for path in ('/documents/', f'/documents/view/{local}', f'/documents/view/{local}/download/{local_ver}', '/documents/notifications'):
        assert no_docs.get(path).status_code == 403
    assert create(no_docs).status_code == 403
    reader = login(app, 7)
    page = reader.get('/documents/').text
    assert 'Local document' in page and 'Foreign confidential' not in page and 'OfficeTwo' not in page
    assert 'Новый документ' not in page
    assert reader.get(f'/documents/view/{local}/download/{local_ver}').data == b'fixture only'
    assert reader.get(f'/documents/view/{foreign}/download/{foreign_ver}').status_code == 404
    assert reader.get(f'/documents/view/{local}/download/{foreign_ver}').status_code == 404
    assert reader.get(f'/documents/view/{foreign}').status_code == 404
    assert 'Foreign notice' not in reader.get('/documents/notifications').text
    assert reader.post(f'/documents/view/{local}/delete').status_code == 403
    assert create(reader).status_code == 403
    assert 'Foreign confidential' in login(app, 8, 'all').get('/documents/').text
    assert 'Foreign confidential' not in login(app, 8, 1).get('/documents/').text


def test_create_related_scope_and_rollback(app):
    manager = login(app, 1)
    for params in ({'org': 2}, {'category_id': 2}, {'responsible_id': 4}, {'responsible_id': 6},
                   {'send_to_approval': 'on', 'approver_id': '5'},
                   {'send_to_approval': 'on', 'approver_id': '7'},
                   {'send_to_approval': 'on', 'approver_id': '1'},
                   {'send_to_approval': 'on', 'approver_id': ['2', '2']}):
        assert create(manager, **params).status_code == 403
    with app.app_context():
        assert Document.query.count() == 0
        assert not list((Path(app.instance_path) / 'documents').glob('*'))
    page = manager.get('/documents/create').text
    assert 'name="title"' in page and 'user4' not in page and 'ForeignCategory' not in page
    assert manager.get('/documents/create?organization_id=2').status_code == 403
    assert create(manager, category_id=1, responsible_id=7).status_code == 302


def test_templates_cross_org_and_notifications(app):
    manager = login(app, 1)
    assert manager.post('/documents/routes', data={'organization_id': 2, 'name': 'Forbidden', 'position[]': 'Chief', 'deadline_days[]': 3}).status_code == 403
    other = login(app, 4, 2)
    assert other.post('/documents/routes', data={'organization_id': 2, 'name': 'Other template', 'position[]': 'Chief', 'deadline_days[]': 3}).status_code == 302
    with app.app_context():
        template_id = DocumentRouteTemplate.query.one().id
    assert 'Other template' not in manager.get('/documents/routes').text
    assert create(manager, send_to_approval='on', route_template_id=template_id, approver_id='2').status_code == 403


def test_approval_sequence_history_and_archive(app):
    manager = login(app, 1)
    doc = doc_id(create(manager, send_to_approval='on', approver_id=['2', '3']))
    first, second = route_ids(app, doc)
    a, b = login(app, 2), login(app, 3)
    assert 'Local document' in a.get('/documents/my-approvals').text
    assert 'Local document' not in b.get('/documents/my-approvals').text
    assert b.post(f'/documents/view/{doc}/step/{second}/decide', data={'decision': 'rejected'}).status_code == 409
    assert a.post(f'/documents/view/{doc}/step/{first}/decide', data={'decision': 'approved'}).status_code == 302
    assert a.post(f'/documents/view/{doc}/step/{first}/decide', data={'decision': 'rejected'}).status_code == 409
    assert 'Local document' in b.get('/documents/my-approvals').text
    assert b.post(f'/documents/view/{doc}/step/{second}/decide', data={'decision': 'approved'}).status_code == 302
    with app.app_context():
        row = db.session.get(Document, doc)
        assert row.status == 'approved' and row.approval_routes.one().status == 'completed'
        filepath = Path(app.instance_path) / row.versions.one().filepath
    assert manager.post(f'/documents/view/{doc}/delete').status_code == 403
    assert login(app, 8, 1).post(f'/documents/view/{doc}/delete').status_code == 403
    assert manager.post(f'/documents/view/{doc}/upload', data={'file': (BytesIO(b'new'), 'new.txt')}).status_code == 403
    assert manager.post(f'/documents/view/{doc}/archive').status_code == 302
    assert manager.post(f'/documents/view/{doc}/delete').status_code == 403
    assert filepath.is_file()
    with app.app_context():
        assert db.session.get(Document, doc).status == 'archived'
        assert DocumentApprovalStep.query.count() == 2


def test_rejected_route_cannot_mutate_replacement_and_comment_scope(app):
    manager = login(app, 1)
    doc = doc_id(create(manager, send_to_approval='on', approver_id=['2', '3']))
    first, second = route_ids(app, doc)
    a = login(app, 2)
    assert a.post(f'/documents/view/{doc}/step/{first}/decide', data={'decision': 'rejected'}).status_code == 302
    assert manager.post(f'/documents/view/{doc}/approval/create', data={'approver_id': '2'}).status_code == 302
    assert login(app, 3).post(f'/documents/view/{doc}/step/{second}/decide', data={'decision': 'approved'}).status_code == 404
    assert manager.post(f'/documents/view/{doc}/delete').status_code == 403
    foreign = doc_id(create(login(app, 4, 2), org=2))
    with app.app_context():
        comment = DocumentComment(document_id=foreign, user_id=4, text='Comment')
        db.session.add(comment); db.session.commit(); cid = comment.id
    assert manager.post(f'/documents/view/{doc}/comment', data={'text': 'invalid', 'parent_id': cid}).status_code == 404
    assert manager.post(f'/documents/view/{doc}/comment', data={'text': 'legitimate'}).status_code == 302


def test_draft_delete_and_upload(app):
    manager = login(app, 1)
    doc = doc_id(create(manager))
    assert manager.post(f'/documents/view/{doc}/upload', data={'file': (BytesIO(b'new'), 'new.txt')}).status_code == 302
    with app.app_context():
        assert DocumentVersion.query.filter_by(document_id=doc).count() == 2
    assert manager.post(f'/documents/view/{doc}/delete').status_code == 302
    with app.app_context():
        assert db.session.get(Document, doc) is None
    assert not list((Path(app.instance_path) / 'documents').glob('*'))


def test_document_pagination_preserves_selection_filters_and_full_totals(app):
    from datetime import UTC, datetime

    moment = datetime.now(UTC).replace(tzinfo=None)
    with app.app_context():
        db.session.add_all(Document(title=f'PageFixture {i:03}', author_id=1,
                                    organization_id=1, category_id=1, status='draft',
                                    updated_at=moment) for i in range(60))
        db.session.add(Document(title='PageFixture Foreign', author_id=4,
                                organization_id=2, category_id=2, status='draft',
                                updated_at=moment))
        db.session.commit()

    client = login(app, 7)
    first = client.get('/documents/?q=PageFixture&status=draft&category_id=1&per_page=25')
    assert first.status_code == 200
    assert 'Найдено документов: 60' in first.text
    assert 'PageFixture 059' in first.text and 'PageFixture 035' in first.text
    assert 'PageFixture 034' not in first.text and 'PageFixture Foreign' not in first.text
    assert 'page=2' in first.text and 'category_id=1' in first.text and 'q=PageFixture' in first.text
    second = client.get('/documents/?q=PageFixture&status=draft&category_id=1&per_page=25&page=2')
    assert 'PageFixture 034' in second.text and 'PageFixture 010' in second.text
    assert 'PageFixture 035' not in second.text and 'PageFixture 009' not in second.text
    last = client.get('/documents/?q=PageFixture&per_page=999&page=999999')
    assert 'PageFixture 009' in last.text and 'PageFixture 000' in last.text
    assert 'PageFixture Foreign' not in last.text


def test_my_approvals_deadline_queue_is_bounded_and_authorized(app):
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC).replace(tzinfo=None)
    with app.app_context():
        def pending(title, due, created, *, org=1, author=1, actor=1, approver=2, earlier=False):
            doc = Document(title=title, author_id=author, organization_id=org,
                           status='on_approval', priority='urgent' if title == 'Первые сроки' else 'normal')
            db.session.add(doc)
            db.session.flush()
            route = DocumentApprovalRoute(document_id=doc.id, created_by=actor, status='active')
            db.session.add(route)
            db.session.flush()
            if earlier:
                db.session.add(DocumentApprovalStep(route_id=route.id, order_index=0,
                    approver_id=3, status='pending', created_at=created, due_at=due))
            db.session.add(DocumentApprovalStep(route_id=route.id, order_index=1 if earlier else 0,
                approver_id=approver, status='pending', created_at=created, due_at=due))
        for i in range(26):
            pending(f'Очередь {i:02d}', now + timedelta(days=i+1), now - timedelta(days=30-i))
        pending('Первые сроки', now - timedelta(hours=1), now)
        pending('Без указанного срока', None, now - timedelta(days=40))
        pending('Чужая организация', now - timedelta(days=1), now, org=2, author=4, actor=4)
        pending('Мой документ', now - timedelta(days=1), now, author=2)
        pending('Мой маршрут', now - timedelta(days=1), now, actor=2)
        pending('Следующий шаг', now - timedelta(days=1), now, earlier=True)
        pending('Другой согласующий', now - timedelta(days=1), now, approver=3)
        db.session.commit()
    client = login(app, 2)
    path = '/documents/my-approvals'
    from sqlalchemy import event

    statements = []
    with app.app_context():
        engine = db.engine

    def track(_connection, _cursor, statement, _parameters, _context, _executemany):
        if 'FROM doc_approval_' in statement or 'FROM documents' in statement:
            statements.append(statement)

    event.listen(engine, 'before_cursor_execute', track)
    try:
        first = client.get(path)
    finally:
        event.remove(engine, 'before_cursor_execute', track)
    # The paginated queue must not issue an additional SELECT for each document/route.
    assert 1 <= len(statements) <= 5, len(statements)
    assert first.status_code == 200 and 'Всего: 28' in first.text
    assert 'Первые сроки' in first.text and 'Очередь 00' in first.text
    assert first.text.index('Первые сроки') < first.text.index('Очередь 00')
    assert 'Очередь 23' in first.text and 'Очередь 24' not in first.text
    assert 'Без указанного срока' not in first.text and 'page=2' in first.text
    assert 'Просрочено' in first.text and 'Срочный' in first.text and 'UTC' in first.text
    for hidden in ('Чужая организация', 'Мой документ', 'Мой маршрут', 'Следующий шаг', 'Другой согласующий'):
        assert hidden not in first.text
    second = client.get(path + '?page=2&per_page=25')
    assert second.status_code == 200 and 'Всего: 28' in second.text
    assert 'Очередь 24' in second.text and 'Очередь 25' in second.text
    assert 'Без указанного срока' in second.text and 'Очередь 00' not in second.text
    assert 'page=1' in second.text and 'per_page=25' in second.text
    assert 'Без указанного срока' in client.get(path + '?page=999999').text
    assert 'Без указанного срока' in client.get(path + '?per_page=50').text
    assert login(app, 7).get(path).status_code == 403
    assert login(app, 6).get(path).status_code == 403
    assert client.post(path).status_code == 405
    with app.app_context():
        assert DocumentApprovalStep.query.filter_by(status='pending').count() == 34
