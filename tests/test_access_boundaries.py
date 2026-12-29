import pytest
from flask import Flask
from flask_socketio import SocketIO
from models import (db, Document, DocumentApprovalRoute, DocumentApprovalStep,
                    Organization, User, UserRole)
from templates.auth.policy import hash_password
from templates.auth.users import bluprint_user_routes
from templates.chat.chat_events import register_chat_handlers
from templates.chat.chat_routes import bluprint_chat_routes
from templates.documents.documents import bluprint_documents, visible_documents
from templates.roles.database_roles import save_role, create_roles_tables, find_role_by_id
from templates.roles.permissions import Permissions as P, Role
from templates.roles.roles_page import bluprint_roles_routes
from templates.base.requirements import get_current_user


@pytest.fixture
def access_app():
    app = Flask(__name__)
    app.config.update(SECRET_KEY='unit-test', TESTING=True, SQLALCHEMY_DATABASE_URI='sqlite://')
    db.init_app(app)
    for blueprint in (bluprint_user_routes, bluprint_roles_routes, bluprint_documents, bluprint_chat_routes):
        app.register_blueprint(blueprint)
    app.add_url_rule('/', 'index', lambda: 'home')
    app.add_url_rule('/scope', 'scope', lambda: [d.id for d in visible_documents(get_current_user())])
    socket = SocketIO(app, async_mode='threading')
    register_chat_handlers(socket)
    with app.app_context():
        db.create_all()
        db.session.add_all([Organization(id=i, name=str(i)) for i in [1, 2]])
        password = hash_password('test-only-password')
        roles = [
            {P.users_manage, P.roles_manage, P.roles_read, P.documents_read, P.documents_approve},
            {P.organizations_manage_all}, set(), {P.documents_manage}]
        for i, rights in enumerate(roles, 1):
            db.session.add(User(id=i, username=f'user{i}', organization_id=2 if i == 3 else 1,
                                password_hash=password, is_active=True))
            role = Role(None, f'role{i}', permissions=rights)
            save_role(role, db.session)
            db.session.add(UserRole(user_id=i, role_id=role.id))
        db.session.add_all([Document(id=i, title=str(i), author_id=1, organization_id=org)
                            for i, org in enumerate([1, 2, None], 1)])
        db.session.commit()
    return app, socket


def login(app, uid=1):
    client = app.test_client()
    result = client.post('/users/login', data={'username':f'user{uid}', 'password':'test-only-password'})
    assert result.status_code == 302
    return client


def test_delegation_bounds(access_app):
    app, _ = access_app
    c = login(app)
    assert c.post('/create_role', data={'name':'x','description':'','organizations_manage_all':'on'}).status_code == 403
    assert c.post('/create_role', data={'name':' Admin ', 'description':''}).status_code == 403
    assert c.post('/edit_role/2', data={'name':'x','description':''}).status_code == 403
    assert c.post('/users/admin/toggle_active/2').status_code == 403
    assert c.post('/users/admin/toggle_active/3').status_code == 404
    for org, role in [(2,1), (1,2), (1,999)]:
        assert c.post('/users/admin/create', data={'organization_id':org, 'roles':role}).status_code == 403
    with app.app_context():
        create_roles_tables(db.session)
        assert P.chat_cross_org_members not in find_role_by_id(2, db.session).permissions


def test_document_scope_overrides_stale_author_and_legacy_role(access_app):
    app, _ = access_app
    c = login(app)
    with c.session_transaction() as s:
        s['role'] = 'superadmin'
    assert c.get('/scope').json == [1]
    assert c.get('/documents/view/2/download/1').status_code == 404
    assert c.post('/documents/view/1/delete').status_code == 403
    assert login(app, 2).get('/scope').json == []
    with app.app_context():
        db.session.get(Document, 1).author_id = 4
        db.session.commit()
    manager = login(app, 4)
    assert manager.post('/documents/view/1/approval/create', data={'approver_id':3}).status_code == 403


def test_approval_is_ordered(access_app):
    app, _ = access_app
    with app.app_context():
        db.session.get(Document, 1).status = 'on_approval'
        db.session.add(DocumentApprovalRoute(id=1, document_id=1, created_by=4))
        for i in (1,2):
            db.session.add(DocumentApprovalStep(id=i, route_id=1, approver_id=1, order_index=i))
        db.session.commit()
    c = login(app)
    assert c.post('/documents/view/1/step/2/decide',data={'decision':'approved'}).status_code == 409
    assert c.post('/documents/view/1/step/1/decide',data={'decision':'approved'}).status_code == 302


def test_logout_revokes_only_one_cookie_and_socket(access_app):
    app, socket = access_app
    first, second = login(app), login(app)
    ws = socket.test_client(app, flask_test_client=first)
    assert ws.is_connected()
    cookie = first.get_cookie('session')
    first.post('/users/logout')
    assert not ws.is_connected()
    first.set_cookie('session', cookie.value)
    assert first.get('/chat/api/rooms').status_code == 401
    assert second.get('/chat/api/rooms').status_code == 200
    with app.app_context():
        user = db.session.get(User, 1)
        user.session_version += 1
        db.session.commit()
    assert second.get('/chat/api/rooms').status_code == 401


def test_reactivation_does_not_restore_revoked_sessions(access_app):
    app, socket = access_app
    with app.app_context():
        db.session.get(User, 3).organization_id = 1
        db.session.commit()
    manager, staff = login(app), login(app, 3)
    ws = socket.test_client(app, flask_test_client=staff)
    assert ws.is_connected()
    for _ in range(2):
        assert manager.post('/users/admin/toggle_active/3').status_code == 302
    assert not ws.is_connected()
    assert staff.get('/chat/api/rooms').status_code == 401
    assert login(app, 3).get('/chat/api/rooms').status_code == 200


def test_document_creation_and_download_are_scoped(access_app, tmp_path):
    from io import BytesIO
    app, _ = access_app
    app.instance_path = str(tmp_path)
    manager = login(app, 4)
    for org, person in [(2, 3), (1, 3)]:
        result = manager.post('/documents/create', data={
            'organization_id': org, 'responsible_id': person, 'title':'test',
            'file':(BytesIO(b'private'), 'document.txt')})
        assert result.status_code == 403
    result = manager.post('/documents/create', data={
        'organization_id':1, 'title':'test', 'file':(BytesIO(b'private'), 'document.txt')})
    assert result.status_code == 302 and result.location.endswith('/view/4')
    assert login(app).get('/documents/view/4/download/1').data == b'private'
    assert login(app, 3).get('/documents/view/4/download/1').status_code == 403
