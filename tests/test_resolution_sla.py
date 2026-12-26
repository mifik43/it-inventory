from datetime import datetime, timedelta

import pytest

from models import Ticket, TicketEvent, db
from templates.helpdesk.sla import (
    RESOLUTION_HOURS,
    resolution_filters,
    resolution_state,
)
from tests.test_helpdesk import app as app  # noqa: PLC0414 - share the fixture
from tests.test_helpdesk import login, submit


class Clock:
    now = datetime(2026, 12, 26, 6, 0)

    @classmethod
    def utcnow(cls):
        return cls.now


@pytest.fixture
def clock(monkeypatch):
    Clock.now = datetime(2026, 12, 26, 6, 0)
    monkeypatch.setattr('templates.helpdesk.routes.datetime', Clock)
    monkeypatch.setattr('templates.helpdesk.workflow.datetime', Clock)
    return Clock


@pytest.mark.parametrize('priority,hours', RESOLUTION_HOURS.items())
def test_new_ticket_resolution_deadline(app, clock, priority, hours):
    client = login(app, 1)
    path = submit(client, priority=priority).location
    assert path
    with app.app_context():
        ticket = Ticket.query.one()
        assert ticket.resolution_due_at == clock.now + timedelta(hours=hours)
    body = client.get(path).text
    assert 'Срок решения' in body and 'Решить до' in body
    assert 'Решить до' in client.get('/helpdesk/').text


def test_overdue_waiting_and_scope(app, clock):
    owner, staff = login(app, 1), login(app, 2)
    path = submit(owner, priority='critical', title='Scoped priority incident').location
    assert staff.post(path, data={'version': 1, 'status': 'waiting', 'comment': 'Waiting for requester'}).status_code == 302
    assert submit(login(app, 4, 2), organization_id=2, priority='critical', title='Other office incident').status_code == 302
    clock.now += timedelta(hours=4)
    assert 'Scoped priority incident' not in staff.get('/helpdesk/?view=resolution_overdue').text
    assert 'Scoped priority incident' in staff.get('/helpdesk/?sla=pending').text
    clock.now += timedelta(seconds=1)
    overdue_url = '/helpdesk/?view=resolution_overdue'
    html = staff.get(overdue_url).text
    assert 'Scoped priority incident' in html and 'Other office incident' not in html
    assert 'Решение просрочено' in staff.get(path).text
    assert 'Scoped priority incident' in owner.get('/helpdesk/?sla=overdue').text
    assert 'Scoped priority incident' not in login(app, 3).get(overdue_url).text
    assert 'Scoped priority incident' not in login(app, 4, 2).get(overdue_url).text
    assert login(app, 4, 2).get(path).status_code == 404
    assert login(app, 2, 'all').get(overdue_url).status_code == 403
    assert staff.get('/helpdesk/?sla=bad').status_code == 400
    assert 'Scoped priority incident' not in staff.get('/helpdesk/?view=overdue').text  # already answered


def test_resolution_boundary_reopen_and_close(app, clock):
    owner, staff = login(app, 1), login(app, 2)
    path = submit(owner, priority='critical').location
    created = clock.now
    clock.now += timedelta(hours=4)
    assert staff.post(path, data={'version': 1, 'status': 'resolved', 'resolution': 'Fixed'}).status_code == 302
    assert 'Решена вовремя' in staff.get(path).text
    assert 'Broken monitor' in staff.get('/helpdesk/?view=all&sla=on_time').text
    # A slow confirmation does not count as a late resolution.
    clock.now += timedelta(hours=1)
    assert owner.post(path, data={'version': 2, 'status': 'closed'}).status_code == 302
    with app.app_context():
        ticket = Ticket.query.one()
        assert ticket.resolved_at == created + timedelta(hours=4)
        assert ticket.closed_at == clock.now
        assert ticket.resolution_due_at == ticket.resolved_at
    assert 'Решена вовремя' in owner.get(path).text
    # Staff reopening a closed incident restores the original deadline.
    assert staff.post(path, data={'version': 3, 'status': 'in_progress', 'comment': 'Problem returned'}).status_code == 302
    with app.app_context():
        ticket = Ticket.query.one()
        assert ticket.resolution_due_at == created + timedelta(hours=4)
        assert ticket.resolved_at is None and ticket.closed_at is None
    assert 'Broken monitor' in owner.get('/helpdesk/?view=resolution_overdue').text
    assert 'Broken monitor' not in staff.get('/helpdesk/?view=all&sla=on_time').text
    clock.now += timedelta(minutes=1)
    assert staff.post(path, data={'version': 4, 'status': 'resolved', 'resolution': 'Fixed again'}).status_code == 302
    assert 'Решена с опозданием' in staff.get(path).text
    assert 'Broken monitor' in staff.get('/helpdesk/?view=all&sla=late').text
    assert 'Broken monitor' not in staff.get('/helpdesk/?view=resolution_overdue').text
    assert owner.post(path, data={'version': 5, 'status': 'in_progress', 'comment': 'Still broken'}).status_code == 302
    assert 'Broken monitor' in staff.get('/helpdesk/?view=resolution_overdue').text
    # Events still preserve both genuine solutions; no synthetic resolution date.
    with app.app_context():
        assert [e.resolution for e in TicketEvent.query.filter(TicketEvent.resolution.is_not(None)).order_by(TicketEvent.id)] == [
            'Fixed', 'Fixed again',
        ]


def test_reprioritize_reuses_original_start_and_records_deadline(app, clock):
    owner, staff = login(app, 1), login(app, 2)
    path = submit(owner, priority='normal').location
    created = clock.now
    clock.now += timedelta(hours=5)
    assert staff.post(path, data={'version': 1, 'priority': 'critical'}).status_code == 302
    assert 'Решение просрочено' in staff.get(path).text
    assert 'Срок решения (МСК)' in staff.get(path).text
    with app.app_context():
        ticket = Ticket.query.one()
        assert ticket.resolution_due_at == created + timedelta(hours=4)
    assert owner.post(path, data={'version': 2, 'priority': 'low'}).status_code == 403
    assert staff.post(path, data={'version': 2, 'priority': 'high', 'status': 'resolved', 'resolution': 'Done'}).status_code == 302
    with app.app_context():
        ticket = Ticket.query.one()
        assert ticket.resolved_at == clock.now
        assert ticket.resolution_due_at == created + timedelta(hours=8)
        assert resolution_state(ticket, clock.now) == 'on_time'
    assert staff.post(path, data={'version': 3, 'priority': 'low'}).status_code == 400


def test_legacy_tickets_not_backfilled_or_counted(app, clock):
    owner, staff = login(app, 1), login(app, 2)
    path = submit(owner).location
    with app.app_context():
        ticket = Ticket.query.one()
        ticket.resolution_due_at = None
        db.session.commit()
    assert 'Срок решения не назначен' in staff.get(path).text
    assert 'Broken monitor' not in staff.get('/helpdesk/?view=resolution_overdue').text
    assert staff.post(path, data={'version': 1, 'priority': 'critical'}).status_code == 302
    clock.now += timedelta(days=10)
    assert staff.post(path, data={'version': 2, 'status': 'resolved', 'resolution': 'Done'}).status_code == 302
    assert 'Срок решения не назначен' in staff.get(path).text
    assert 'Broken monitor' in staff.get('/helpdesk/?view=all&sla=untracked').text
    assert 'Broken monitor' not in staff.get('/helpdesk/?view=all&sla=on_time').text
    assert 'Broken monitor' not in staff.get('/helpdesk/?view=all&sla=late').text
    assert owner.post(path, data={'version': 3, 'status': 'in_progress', 'comment': 'Still happening'}).status_code == 302
    with app.app_context():
        ticket = Ticket.query.one()
        assert ticket.resolution_due_at is None and ticket.resolved_at is None
        filters = resolution_filters(clock.now)
        assert Ticket.query.filter(filters['untracked']).count() == 1
        assert Ticket.query.filter(filters['overdue']).count() == 0
