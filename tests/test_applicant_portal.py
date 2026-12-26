"""Role provisioning, real application route boundary and requester ownership."""
from io import BytesIO
from uuid import uuid4

from flask.testing import FlaskClient

from models import (
    Organization,
    Permission,
    Role,
    SystemSettings,
    Ticket,
    TicketEvent,
    User,
    UserRole,
)
from templates.auth.policy import hash_password
from templates.roles.database_roles import create_roles_tables


def test_seed_applicant_role_once(app_and_db):
    _app, session = app_and_db
    role = Role.query.filter_by(name='Заявитель HelpDesk').one()
    assert {p.name for p in role.permissions} == {'helpdesk_submit'}
    role.permissions.clear()
    session.commit()
    create_roles_tables(session)
    assert not role.permissions  # Administrator's explicit revocation persists.
    session.delete(role)
    session.commit()
    create_roles_tables(session)
    assert not Role.query.filter_by(name='Заявитель HelpDesk').first()
    assert SystemSettings.query.filter_by(key='helpdesk_applicant_role_seeded_v1').one()


def test_applicant_portal_isolated(app_and_db):
    app, session = app_and_db
    role = Role.query.filter_by(name='Заявитель HelpDesk').one()
    one, two = Organization(name='Applicants'), Organization(name='Other office')
    session.add_all((one, two))
    session.flush()
    users = []
    for username, org in [('applicant_a', one), ('applicant_b', one), ('applicant_c', two)]:
        person = User(username=username, password_hash=hash_password('synthetic-password'),
                      first_name=username, organization_id=org.id, is_active=True)
        session.add(person)
        session.flush()
        session.add(UserRole(user_id=person.id, role_id=role.id))
        users.append(person)
    # Historical non-functional grants must not expand the applicant's actual scope.
    legacy = Role(name='Legacy compatibility fixture', permissions=Permission.query.filter(
        Permission.name.in_(['chat', 'view_dashboard', 'settings_manage'])).all())
    session.add(legacy)
    session.flush()
    session.add(UserRole(user_id=users[0].id, role_id=legacy.id))
    session.commit()
    one_id, two_id, owner_id = one.id, two.id, users[0].id
    class FreshClient(FlaskClient):
        # app_and_db retains an outer application context for ORM assertions.
        # Each actual request must have its own g cache, just like production.
        def open(self, *args, **kwargs):
            with app.app_context():
                return super().open(*args, **kwargs)

    clients = []
    for person in users:
        client = FreshClient(app)
        client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
        login = client.post('/users/login', data={'username': person.username, 'password': 'synthetic-password'})
        assert login.status_code == 302
        clients.append(client)
    owner, peer, foreign = clients
    root = owner.get('/', follow_redirects=True)
    assert root.status_code == 200 and 'Подать заявку' in root.text
    assert 'Здравствуйте, applicant_a' in root.text
    assert 'inventory-nav' not in root.text and 'Поиск по сайту' not in root.text
    assert owner.get('/helpdesk/new').status_code == 200
    assert 'Создать и открыть чат' in owner.get('/helpdesk/new').text
    assert 'name="requester_id"' not in owner.get('/helpdesk/new').text
    assert 'name="device_id"' not in owner.get('/helpdesk/new').text
    # Authorization from DB, not permissions left in a signed session.
    with owner.session_transaction() as state:
        state['permissions'] = ['devices_read', 'password_manager_read', 'settings_manage']
        state['current_org_id'] = 'all'
        token = state['browser_csrf_token']
    payload = {'organization_id': one_id, 'title': 'Private issue', 'description': 'Synthetic',
                   'priority': 'normal', 'csrf_token': token, 'request_key': str(uuid4())}
    assert owner.post('/helpdesk/new', data={**payload, 'organization_id': two_id}).status_code == 403
    assert owner.post('/helpdesk/new', data={**payload, 'csrf_token': 'bad'}).status_code == 403
    assert owner.post('/helpdesk/new', data={**payload, 'requester_id': owner_id}).status_code == 403
    result = owner.post('/helpdesk/new', data={**payload, 'attachments': (BytesIO(b'test'), 'sample.txt')})
    assert result.status_code == 302 and '/helpdesk/chats/' in result.location
    ticket = Ticket.query.filter_by(title='Private issue').one()
    tid, aid = ticket.id, TicketEvent.query.filter_by(ticket_id=ticket.id).one().attachments[0].id
    assert ticket.requester_id == owner_id
    assert 'Private issue' in owner.get('/helpdesk/portal').text
    assert owner.get(f'/helpdesk/{tid}/files/{aid}').data == b'test'
    for client in (peer, foreign):
        assert 'Private issue' not in client.get('/helpdesk/portal').text
        assert 'Private issue' not in client.get('/helpdesk/chats/feed').text
        assert client.get(f'/helpdesk/chats/{tid}').status_code == 404
        assert client.get(f'/helpdesk/{tid}').status_code == 404
        assert client.get(f'/helpdesk/{tid}/files/{aid}').status_code == 404
        assert client.get('/helpdesk/chats/feed', query_string={'ticket_id': tid}).status_code == 404
    for path in ('/roles', '/users/admin', '/helpdesk/board', '/helpdesk/statistics', '/search/',
                 '/sites/', '/warehouse/', '/expenses/', '/notifications/unknown'):
        assert owner.get(path).status_code in (403, 404), path
    assert owner.get('/static/css/helpdesk.css').status_code == 200
    assert owner.get('/static/css/workspace.css').status_code == 200
    assert owner.get('/static/js/theme-toggle.js').status_code == 200
    assert owner.get('/static/uploads/secret.txt').status_code == 404
    assert owner.post(f'/helpdesk/chats/{tid}/action',
                      data={'csrf_token': token, 'action': 'claim'}).status_code == 403
    # Exhaustively verify application endpoints outside the explicit applicant allowlist.
    from templates.helpdesk.applicant import ACCOUNT_ENDPOINTS, TICKET_ENDPOINTS
    for rule in app.url_map.iter_rules():
        if 'GET' not in rule.methods or rule.endpoint in ACCOUNT_ENDPOINTS | TICKET_ENDPOINTS | {'static'}:
            continue
        values = {arg: next(iter(getattr(rule._converters.get(arg), 'items', ()) or (1,)))
                  for arg in rule.arguments}
        values.update(rule.defaults or {})
        built = rule.build(values, append_unknown=False)
        assert built is not None, rule.endpoint
        path = built[1]
        assert owner.get(path).status_code in (403, 404), path
    from app import socketio
    with app.app_context():
        socket = socketio.test_client(app, flask_test_client=owner)
        assert not socket.is_connected()
    assert owner.get('/users/change_password').status_code == 200
    changed = owner.post('/users/change_password', data={'old_password': 'synthetic-password',
                         'new_password': 'synthetic-new-password', 'confirm_password': 'synthetic-new-password'},
                         follow_redirects=True)
    assert changed.status_code == 200 and 'Подать заявку' in changed.text
    role.permissions.clear()
    session.commit()
    assert owner.get('/helpdesk/portal').status_code == 403
    assert owner.get('/users/admin').status_code == 403
    assert owner.get('/').status_code == 503
    assert owner.post('/users/logout').status_code == 302
    assert owner.get('/helpdesk/portal').status_code == 403
