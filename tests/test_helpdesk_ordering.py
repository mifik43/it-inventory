"""The visible ticket queue can be ordered consistently without changing workflow."""
# ruff: noqa: F811
from datetime import UTC, datetime, timedelta

from models import Ticket, db
from tests.test_helpdesk import app, login  # noqa: F401
from tests.test_helpdesk_board import create_ticket, token_and_version


def seed_queue(app):
    owner = login(app, 1)
    ids = {name: create_ticket(owner, title=name, priority=priority) for name, priority in (
        ('Rank critical', 'critical'), ('Rank deadline', 'low'),
        ('Rank answered', 'normal'), ('Rank legacy', 'normal'),
        ('Rank newest', 'high'), ('Rank closed', 'critical'),
    )}
    ids['Rank peer'] = create_ticket(login(app, 3), title='Rank peer')
    ids['Rank foreign'] = create_ticket(login(app, 4, org=2), organization_id=2, title='Rank foreign')
    now = datetime.now(UTC).replace(tzinfo=None)
    with app.app_context():
        for i, ticket_id in enumerate(ids.values()):
            row = db.session.get(Ticket, ticket_id)
            row.created_at = now - timedelta(days=8-i)
            row.updated_at = now - timedelta(minutes=8-i)
            row.response_due_at = now + timedelta(hours=5)
            row.resolution_due_at = now + timedelta(hours=8)
        row = db.session.get(Ticket, ids['Rank deadline'])
        row.resolution_due_at = now - timedelta(minutes=30)
        row = db.session.get(Ticket, ids['Rank answered'])
        row.first_response_at = now - timedelta(hours=1)
        row.response_due_at = now - timedelta(days=2)
        row.resolution_due_at = now + timedelta(hours=1)
        row = db.session.get(Ticket, ids['Rank legacy'])
        row.resolution_due_at = None
        row.first_response_at = now - timedelta(hours=1)
        row.response_due_at = now - timedelta(days=3)
        row = db.session.get(Ticket, ids['Rank closed'])
        row.status = 'closed'
        row.response_due_at = now - timedelta(days=4)
        row.resolution_due_at = now - timedelta(days=4)
        row.resolved_at = row.closed_at = now
        db.session.commit()
    return ids


def before(body, *names):
    offsets = [body.index(name) for name in names]
    assert offsets == sorted(offsets), names


def test_ordering_in_list_and_board_respects_scope(app):
    seed_queue(app)
    staff, owner = login(app, 2), login(app, 1)
    for endpoint in ('/helpdesk/', '/helpdesk/board'):
        url = endpoint + '?view=open&sort='
        body = staff.get(url + 'urgency').text
        before(body, 'Rank deadline', 'Rank critical', 'Rank newest')
        body = staff.get(url + 'deadline').text
        before(body, 'Rank deadline', 'Rank answered', 'Rank critical', 'Rank legacy')
        body = staff.get(url + 'oldest').text
        before(body, 'Rank critical', 'Rank deadline', 'Rank answered', 'Rank newest')
        body = staff.get(url + 'activity').text
        before(body, 'Rank peer', 'Rank newest', 'Rank legacy', 'Rank answered')
        assert 'Rank foreign' not in body and 'Rank closed' not in body
        assert 'name="sort"' in body and 'value="activity" selected' in body
        body = owner.get(url + 'activity').text
        assert 'Rank peer' not in body and 'Rank foreign' not in body
        assert owner.get(url + 'wrong').status_code == 400
        assert owner.get(url + 'oldest&sort=deadline').status_code == 400
        assert login(app, 5).get(url + 'deadline').status_code == 403
    response = staff.get('/helpdesk/?view=all&sort=deadline')
    before(response.text, 'Rank deadline', 'Rank answered', 'Rank legacy')
    before(response.text, 'Rank answered', 'Rank closed')
    with app.app_context():
        assert Ticket.query.count() == 8


def test_sort_stays_in_links_and_confirmed_move(app):
    ids = seed_queue(app)
    staff = login(app, 2)
    for endpoint in ('/helpdesk/', '/helpdesk/board'):
        response = staff.get(endpoint + '?view=open&sort=oldest&priority=critical')
        assert response.status_code == 200 and 'sort=oldest' in response.text
        assert 'priority=critical' in response.text
    ticket_id = ids['Rank critical']
    path = f'/helpdesk/board/{ticket_id}/move?view=open&sort=oldest'
    data = token_and_version(app, staff, ticket_id)
    assert staff.post(path, data={'version': data['version'], 'status': 'in_progress'}).status_code == 403
    assert staff.post(path + '&sort=activity', data={**data, 'status': 'in_progress'}).status_code == 400
    result = staff.post(path, data={**data, 'status': 'in_progress'})
    assert result.status_code == 200 and 'sort=oldest' in result.json['redirect']
    assert staff.get(result.json['redirect']).status_code == 200
