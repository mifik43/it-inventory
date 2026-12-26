"""Report measures, period boundaries, and real permission checks."""
# ruff: noqa: F811
from datetime import UTC, datetime, timedelta

from models import Organization, Ticket, db
from templates.helpdesk.statistics import compliance, mean_duration, summarize
from tests.test_helpdesk import app, login  # noqa:F401


def seed(org, now, *, days, status, response=None, resolution=None, due=True, assignee=None):
    created = now - timedelta(days=days)
    row = Ticket(organization_id=org, requester_id=1, assignee_id=assignee,
                 title='Fixture ticket', description='confidential-body-not-in-statistics',
                 status=status, priority='high', created_at=created, updated_at=now,
                 first_response_at=created + timedelta(minutes=response) if response is not None else None,
                 response_due_at=created + timedelta(hours=1),
                 resolution_due_at=created + timedelta(hours=8) if due else None,
                 resolved_at=created + timedelta(minutes=resolution) if resolution is not None else None,
                 resolution='confidential-solution-not-in-statistics' if resolution is not None else None,
                 spent_minutes=30)
    db.session.add(row)
    return row


def test_support_metrics_cohort_and_live_queue(app):
    now = datetime.now(UTC).replace(tzinfo=None)
    with app.app_context():
        seed(1, now, days=2, status='resolved', response=30, resolution=120, assignee=2)
        seed(1, now, days=1, status='closed', response=90, resolution=600, assignee=2)
        seed(1, now, days=0.1, status='in_progress', response=None, assignee=2)
        seed(1, now, days=90, status='new', response=None, assignee=None)
        seed(1, now, days=1, status='waiting', due=False, response=20)
        seed(1, now, days=100, status='closed', response=15, resolution=20)
        seed(2, now, days=1, status='new', assignee=4)
        db.session.commit()
        data = summarize(Ticket.query.filter(Ticket.organization_id == 1), 7, now)
        count = data['total']
        assert count['created'] == 4 and count['finished'] == 2 and count['queue'] == 3
        assert count['queue_response_overdue'] == 2 and count['queue_resolution_overdue'] == 1
        assert count['response_met'] == 2 and count['response_late'] == 1 and count['response_overdue'] == 1
        assert compliance(count, 'response') == 50
        assert count['resolution_met'] == 1 and count['resolution_late'] == 1
        assert count['resolution_pending'] == 1 and count['resolution_unknown'] == 1
        assert compliance(count, 'resolution') == 50
        assert mean_duration(count, 'response') == '47 мин'
        assert mean_duration(count, 'resolution') == '6 ч 0 мин'
        assert count['spent_minutes'] == 120
        assert sum(amount for _, amount in data['daily']) == 4
        assert {name for name, _ in data['organizations']} == {'Org1'}

    staff = login(app, 2)
    result = staff.get('/helpdesk/statistics?days=7')
    assert result.status_code == 200 and 'SLA решения' in result.text
    assert 'Org1' in result.text and 'user2' in result.text
    assert 'Org2' not in result.text and 'user4' not in result.text
    assert 'confidential-body-not-in-statistics' not in result.text
    assert 'confidential-solution-not-in-statistics' not in result.text
    assert staff.get('/helpdesk/statistics?days=1').status_code == 400
    assert login(app, 1).get('/helpdesk/statistics').status_code == 403
    assert login(app, 5).get('/helpdesk/statistics').status_code == 403
    assert login(app, 2, 2).get('/helpdesk/statistics').status_code == 403
    assert 'Org2' in login(app, 7, 'all').get('/helpdesk/statistics').text
    assert 'Org2' not in login(app, 7, 1).get('/helpdesk/statistics').text


def test_empty_report_and_no_denominator(app):
    response = login(app, 2).get('/helpdesk/statistics')
    assert response.status_code == 200
    assert 'Нет завершённых измерений' in response.text
    assert 'Нет заявок по выбранным условиям' in response.text


def test_statistics_on_full_postgresql_application(logged_in_admin):
    client = logged_in_admin
    now = datetime.now(UTC).replace(tzinfo=None)
    org = Organization(name='Synthetic support metrics')
    db.session.add(org)
    db.session.flush()
    org_id = org.id
    seed(org_id, now, days=2, status='resolved', response=30, resolution=120)
    db.session.commit()
    with client.session_transaction() as state:
        state['current_org_id'] = org_id
    response = client.get('/helpdesk/statistics?days=30')
    assert response.status_code == 200
    assert 'Synthetic support metrics' in response.text and '100%' in response.text
    assert 'confidential-body-not-in-statistics' not in response.text
