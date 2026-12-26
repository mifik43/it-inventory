"""Support chat honors ticket ownership, organization and assignment."""
from io import BytesIO
from uuid import uuid4

from models import Ticket, TicketAttachment, TicketEvent, TicketNotification, db
from tests.test_helpdesk import app, login  # noqa: F401


def token(client):
    client.get('/helpdesk/new?chat=1')
    with client.session_transaction() as state:
        return state['browser_csrf_token']


def create(client, csrf, **overrides):
    return client.post('/helpdesk/new', data={'chat': '1', 'csrf_token': csrf, 'organization_id': '1',
                        'request_key': str(uuid4()), 'title': 'Broken monitor', 'description': 'No image',
                        'priority': 'normal', **overrides})


def action(client, path, csrf, kind, **overrides):
    return client.post(path + '/action', data={'csrf_token': csrf, 'action': kind, **overrides})


def test_user_creation_claim_conversation_and_completion(app):
    owner, staff, second = login(app, 1), login(app, 2), login(app, 7)
    t1, t2, t3 = token(owner), token(staff), token(second)
    key = str(uuid4())
    path = create(owner, t1, request_key=key).location
    assert path == '/helpdesk/chats/1'
    assert create(owner, t1, request_key=key).location == path
    assert create(owner, t1, request_key=key, title='Different').status_code == 409
    other = create(owner, t1, title='Second request').location
    assert other == '/helpdesk/chats/2'
    assert 'Broken monitor' in staff.get('/helpdesk/chats?view=free').text
    assert 'Second request' in staff.get('/helpdesk/chats?view=free').text
    assert 'Принять в работу' in staff.get(path).text
    assert action(owner, path, t1, 'claim').status_code == 403
    assert action(staff, path, t2, 'claim').status_code == 303
    assert action(second, path, t3, 'claim').status_code == 409
    assert 'Исполнитель' in owner.get(path).text and 'user2' in owner.get(path).text
    assert 'Broken monitor' not in second.get('/helpdesk/chats?view=free').text
    assert 'Second request' in second.get('/helpdesk/chats?view=free').text
    assert action(second, other, t3, 'claim').status_code == 303
    assert 'Broken monitor' in staff.get('/helpdesk/chats?view=mine').text
    assert 'Second request' not in staff.get('/helpdesk/chats?view=mine').text
    assert action(second, path, t3, 'send', key=str(uuid4()), comment='Wrong tech').status_code == 409
    assert action(staff, path, t2, 'send', key=str(uuid4()), comment='Check cable').status_code == 303
    message_key = str(uuid4())
    assert action(owner, path, t1, 'send', key=message_key, comment='Checked').status_code == 303
    assert action(owner, path, t1, 'send', key=message_key, comment='Checked').status_code == 303
    assert action(owner, path, t1, 'send', key=message_key, comment='Changed').status_code == 409
    with app.app_context():
        ticket = db.session.get(Ticket, 1)
        assert ticket.assignee_id == 2 and ticket.first_response_at
        assert TicketEvent.query.filter_by(chat_request_key=message_key).count() == 1
        version = TicketEvent.query.filter_by(ticket_id=1).order_by(TicketEvent.id.desc()).first().id
    feed = owner.get(f'/helpdesk/chats/feed?ticket_id=1&version={version - 1}')
    assert feed.status_code == 200 and feed.cache_control.no_store
    assert 'Check cable' in feed.json['messages'] and 'Checked' in feed.json['messages']
    assert 'Wrong tech' not in feed.json['messages']
    assert action(owner, path, t1, 'read', version=str(version)).status_code == 204
    assert action(staff, path, t2, 'resolve', status='resolved', version=str(version-1), resolution='Done').status_code == 409
    assert action(staff, path, t2, 'resolve', status='resolved', version=str(version), resolution='Display fixed').status_code == 303
    assert 'Broken monitor' not in owner.get('/helpdesk/chats').text
    assert 'Broken monitor' in owner.get('/helpdesk/?view=done').text
    assert 'Display fixed' in owner.get(path).text and 'Диалог завершён' in owner.get(path).text
    assert action(owner, path, t1, 'send', key=str(uuid4()), comment='After completion').status_code == 409
    with app.app_context():
        assert db.session.get(Ticket, 1).status == 'resolved' and db.session.get(Ticket, 2).status == 'in_progress'
        version = TicketEvent.query.filter_by(ticket_id=1).order_by(TicketEvent.id.desc()).first().id
        assert TicketNotification.query.filter_by(user_id=1, event_id=version).one().read_at is None
    assert action(owner, path, t1, 'confirm', status='closed', version=str(version)).status_code == 303
    with app.app_context():
        assert db.session.get(Ticket, 1).status == 'closed'
        assert db.session.get(Ticket, 1).resolution == 'Display fixed'


def test_staff_form_on_behalf_of_user_and_scope(app):
    staff = login(app, 2)
    t = token(staff)
    assert 'Заявитель' in staff.get('/helpdesk/new?chat=1').text
    assert create(staff, t, requester_id='4').status_code == 403  # different organization
    assert create(staff, t, requester_id='5').status_code == 403  # not a HelpDesk participant
    assert create(staff, t, requester_id='6').status_code == 403  # inactive
    path = create(staff, t, requester_id='1', title='Created for user').location
    assert path
    user = login(app, 1)
    assert 'Created for user' in user.get(path).text
    assert login(app, 3).get(path).status_code == 404
    assert login(app, 4, org=2).get(path).status_code == 404
    assert login(app, 7, org=2).get(path).status_code == 404
    assert login(app, 5).get(path).status_code == 403
    assert login(app, 3).get('/helpdesk/chats/feed?ticket_id=1').status_code == 404
    assert create(user, token(user), requester_id='3').status_code == 403
    assert create(user, 'bad').status_code == 403
    assert action(staff, path, 'bad', 'claim').status_code == 403
    assert action(staff, path, t, 'claim', assignee_id='4').status_code == 400
    assert action(staff, path, t, 'claim').status_code == 303
    assert action(staff, path, t, 'send', comment='', key=str(uuid4())).status_code == 400
    assert action(user, path, token(user), 'send', key=str(uuid4()), attachments=(BytesIO(b'fixture'), 'test.txt')).status_code == 303
    with app.app_context():
        assert Ticket.query.one().requester_id == 1
        file_id = TicketAttachment.query.one().id
        assert TicketEvent.query.order_by(TicketEvent.id).first().author_id == 2
    assert user.get(f'/helpdesk/1/files/{file_id}').data == b'fixture'
    assert login(app, 3).get(f'/helpdesk/1/files/{file_id}').status_code == 404
