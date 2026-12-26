"""Kanban uses the same visibility, versions, workflow and notifications as the list."""
# ruff: noqa: F811
from datetime import UTC, datetime, timedelta

from werkzeug.datastructures import MultiDict

from models import ModuleSettings, Ticket, TicketEvent, TicketNotification, db
from tests.test_helpdesk import app, login, submit  # noqa: F401


def create_ticket(client, **values):
    reply = submit(client, **values)
    assert reply.status_code == 302
    return int(reply.location.rsplit('/', 1)[-1])


def token_and_version(app, client, ticket_id):
    assert client.get('/helpdesk/board').status_code == 200
    with client.session_transaction() as state:
        token = state['browser_csrf_token']
    with app.app_context():
        version = TicketEvent.query.filter_by(ticket_id=ticket_id).order_by(TicketEvent.id.desc()).first().id
    return {'csrf_token': token, 'version': str(version)}


def test_board_scope_filters_and_existing_entry_points(app):
    owner, staff, peer = login(app, 1), login(app, 2), login(app, 3)
    first = create_ticket(owner, title='Office printer', site_id=1, device_id=1, priority='critical')
    second = create_ticket(peer, title='Another employee', device_id=3, priority='low')
    foreign = create_ticket(login(app, 4, org=2), organization_id=2, title='Foreign ticket')
    assert '/helpdesk/board' in staff.get('/helpdesk/').text
    html = staff.get('/helpdesk/board').text
    assert 'Office printer' in html and 'Another employee' in html and 'Foreign ticket' not in html
    assert '/devices/1/card' in html and f'data-kanban-ticket="{first}"' in html
    assert 'data-kanban-moves="in_progress waiting resolved"' in html
    own = owner.get('/helpdesk/board').text
    assert 'Office printer' in own and 'Another employee' not in own and 'Foreign ticket' not in own
    assert 'data-kanban-moves=' not in own
    assert peer.get('/helpdesk/board?view=mine').status_code == 400
    assert login(app, 5).get('/helpdesk/board').status_code == 403
    assert staff.get('/helpdesk/board?site_id=2').status_code == 404
    assert staff.get('/helpdesk/board?device_id=2').status_code == 404
    assert staff.get('/helpdesk/board?view=bad').status_code == 400
    assert staff.get('/helpdesk/board?priority=bad').status_code == 400
    assert staff.get('/helpdesk/board?device_id=foo').status_code == 400
    for query in ('q=Office', 'priority=critical', 'site_id=1', 'device_id=1'):
        html = staff.get('/helpdesk/board?' + query).text
        assert f'data-kanban-ticket="{first}"' in html and f'data-kanban-ticket="{second}"' not in html
    assert f'data-kanban-ticket="{foreign}"' not in login(app, 7, org=1).get('/helpdesk/board').text
    assert f'data-kanban-ticket="{foreign}"' in login(app, 7, org='all').get('/helpdesk/board').text
    assert client_cache_no_store(staff.get('/helpdesk/board'))
    with app.app_context():
        db.session.add(ModuleSettings(module_key='helpdesk', display_name='HelpDesk', is_enabled=False))
        db.session.commit()
    assert staff.get('/helpdesk/board').status_code == 404


def client_cache_no_store(response):
    return response.cache_control.no_store


def test_confirmed_board_move_uses_normal_workflow_and_optimistic_version(app):
    owner, staff, peer = login(app, 1), login(app, 2), login(app, 3)
    ticket_id = create_ticket(owner)
    path = f'/helpdesk/board/{ticket_id}/move'
    data = token_and_version(app, staff, ticket_id)
    assert staff.post(path, data={'version': data['version'], 'status': 'in_progress'}).status_code == 403
    assert staff.post(path, data={**data, 'status': 'closed'}).status_code == 403
    assert staff.post(path, data={**data, 'status': 'in_progress', 'assignee_id': 2}).status_code == 400
    assert staff.post(path, data=MultiDict([*data.items(), ('status', 'waiting'), ('status', 'resolved')])).status_code == 400
    assert staff.post(path, headers={'Origin': 'https://other.invalid'}, data={**data, 'status': 'in_progress'}).status_code == 403
    assert peer.post(path, data={**token_and_version(app, peer, ticket_id), 'status': 'in_progress'}).status_code == 404
    assert owner.post(path, data={**token_and_version(app, owner, ticket_id), 'status': 'in_progress'}).status_code == 403
    result = staff.post(path + '?view=all&next=https://other.invalid', data={**data, 'status': 'in_progress'})
    assert result.status_code == 200 and result.json['redirect'].startswith('/helpdesk/board?')
    assert 'other.invalid' not in result.json['redirect']
    with app.app_context():
        row = db.session.get(Ticket, ticket_id)
        assert row.status == 'in_progress' and row.first_response_at is None
        event = TicketEvent.query.filter_by(ticket_id=ticket_id).order_by(TicketEvent.id.desc()).first()
        assert event.author_id == 2 and 'Новая → В работе' in event.changes
        assert TicketNotification.query.filter_by(user_id=1, event_id=event.id).count() == 1
    assert staff.post(path, data={**data, 'status': 'waiting', 'comment': 'Stale'}).status_code == 409
    data = token_and_version(app, staff, ticket_id)
    assert staff.post(path, data={**data, 'status': 'waiting'}).status_code == 400
    assert staff.post(path, data={**data, 'status': 'waiting', 'comment': 'Which connector?'}).status_code == 200
    data = token_and_version(app, staff, ticket_id)
    assert staff.post(path, data={**data, 'status': 'resolved'}).status_code == 400
    assert staff.post(path, data={**data, 'status': 'resolved', 'resolution': 'Replace connector'}).status_code == 200
    data = token_and_version(app, owner, ticket_id)
    assert owner.post(path, data={**data, 'status': 'in_progress'}).status_code == 400
    assert owner.post(path, data={**data, 'status': 'in_progress', 'comment': 'Still broken'}).status_code == 200
    data = token_and_version(app, staff, ticket_id)
    assert staff.post(path, data={**data, 'status': 'resolved', 'resolution': 'New connector'}).status_code == 200
    result = owner.post(path, data={**token_and_version(app, owner, ticket_id), 'status': 'closed'})
    assert result.status_code == 200
    with app.app_context():
        row = db.session.get(Ticket, ticket_id)
        assert row.status == 'closed' and row.resolution == 'New connector' and row.first_response_at and row.closed_at
        assert TicketEvent.query.filter_by(ticket_id=ticket_id).count() == 7
    assert 'New connector' in owner.get(f'/helpdesk/{ticket_id}').text


def test_board_paginates_each_status_without_hiding_active_tickets(app):
    staff = login(app, 2)
    active = create_ticket(login(app, 1), title='Active ticket')
    now = datetime.now(UTC).replace(tzinfo=None)
    with app.app_context():
        for number in range(1000, 1024):
            row = Ticket(id=number, organization_id=1, requester_id=1, title=f'Closed {number}', description='old',
                         priority='normal', status='closed', created_at=now, response_due_at=now,
                         updated_at=now + timedelta(seconds=number), closed_at=now, resolved_at=now)
            db.session.add(row)
            db.session.flush()
            db.session.add(TicketEvent(ticket_id=number, author_id=2, created_at=now, changes='Closed'))
        db.session.commit()
    first = staff.get('/helpdesk/board').text
    assert f'data-kanban-ticket="{active}"' in first
    assert 'Closed 1023' in first and 'Closed 1000' not in first
    assert 'page_closed=2' in first
    second = staff.get('/helpdesk/board?page_closed=2').text
    assert f'data-kanban-ticket="{active}"' in second
    assert 'Closed 1000' in second and 'Closed 1023' not in second
    assert first.count('data-kanban-ticket=') == 21 and second.count('data-kanban-ticket=') == 5
    assert 'Closed 1000' in staff.get('/helpdesk/board?page_closed=999999').text
    assert 'Closed 1023' not in staff.get('/helpdesk/board?view=open').text


def test_board_preserves_resolution_sla_filters_and_move_workflow(app):
    owner, staff = login(app, 1), login(app, 2)
    due = create_ticket(owner, title='Expired service')
    fresh = create_ticket(owner, title='Fresh service')
    now = datetime.now(UTC).replace(tzinfo=None)
    with app.app_context():
        row = db.session.get(Ticket, due)
        row.resolution_due_at = now - timedelta(minutes=5)
        db.session.get(Ticket, fresh).resolution_due_at = now + timedelta(hours=5)
        db.session.commit()
    assert staff.get('/helpdesk/board?sla=bad').status_code == 400
    for url in ('/helpdesk/board?view=resolution_overdue', '/helpdesk/board?view=all&sla=overdue'):
        page = staff.get(url)
        assert page.status_code == 200 and 'Expired service' in page.text and 'Fresh service' not in page.text
    page = staff.get('/helpdesk/?view=resolution_overdue&sla=overdue')
    assert page.status_code == 200 and 'Канбан-доска' in page.text
    assert 'view=resolution_overdue' in page.text and 'sla=overdue' in page.text
    response = staff.post('/helpdesk/board/' + str(due) + '/move?view=all&sla=overdue',
                          data={**token_and_version(app, staff, due), 'status': 'resolved', 'resolution': 'Fixed'})
    assert response.status_code == 200 and 'sla=overdue' in response.json['redirect']
    assert 'Expired service' not in staff.get(response.json['redirect']).text
    page = staff.get('/helpdesk/board?view=all&sla=late')
    assert 'Expired service' in page.text and 'Fresh service' not in page.text
    with app.app_context():
        assert db.session.get(Ticket, due).resolution_due_at < db.session.get(Ticket, due).resolved_at
