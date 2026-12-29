"""Unsaved conflict drafts are preserved without enabling a blind retry."""
# ruff: noqa: F811
from io import BytesIO

from models import Ticket, TicketAttachment, TicketEvent, TicketNotification
from tests.test_helpdesk import app, login, submit  # noqa: F401


def test_stale_helpdesk_reply_keeps_draft_when_ticket_closes(app):
    owner, staff, other = login(app, 1), login(app, 2), login(app, 1)
    path = submit(owner, title='Concurrent reply').location
    assert staff.post(path, data={'version': '1', 'status': 'resolved', 'resolution': 'Fixed device'}).status_code == 302
    assert 'name="version" value="2"' in other.get(path).text
    assert owner.post(path, data={'version': '2', 'status': 'closed'}).status_code == 302
    draft = {'version': '2', 'comment': '<script>Keep this draft</script>', 'status': 'in_progress'}
    response = other.post(path, data=draft)
    assert response.status_code == 409
    assert '&lt;script&gt;Keep this draft&lt;/script&gt;' in response.text
    assert 'Черновик не отправлен' in response.text
    assert 'name="version" value="3"' not in response.text
    assert 'Сохранить и уведомить' not in response.text
    assert 'Открыть актуальную заявку' in response.text
    assert 'Fixed device' in response.text
    assert login(app, 3).post(path, data=draft).status_code == 404
    assert other.post(path, data=draft, headers={'Origin': 'https://other.invalid'}).status_code == 403
    with app.app_context():
        ticket = Ticket.query.one()
        assert ticket.status == 'closed' and ticket.resolution == 'Fixed device'
        assert TicketEvent.query.filter_by(ticket_id=ticket.id).count() == 3
        assert TicketNotification.query.filter_by(event_id=3).count() > 0


def test_stale_staff_changes_do_not_gain_fresh_version_or_expose_other_staff(app):
    owner, staff = login(app, 1), login(app, 2)
    path = submit(owner, title='Staff conflict').location
    assert owner.post(path, data={'version': '1', 'comment': 'New requester note'}).status_code == 302
    payload = {'version': '1', 'status': 'resolved', 'priority': 'critical', 'resolution': 'Draft solution',
               'minutes': '30', 'comment': 'Draft response', 'assignee_id': '4',
               'attachments': (BytesIO(b'synthetic draft only'), 'private-draft.txt')}
    response = staff.post(path, data=payload)
    assert response.status_code == 409
    for value in ('Draft solution', 'Draft response', '30', 'Критический', 'Решена',
                  'Выбранный исполнитель недоступен'):
        assert value in response.text
    assert 'user4' not in response.text
    assert 'Вложения не сохранены' in response.text and 'private-draft.txt' not in response.text
    assert 'name="version" value="2"' not in response.text
    assert 'Сохранить и уведомить' not in response.text
    assert 'Взять в работу' not in response.text
    # Another user's arbitrary staff-only form fields must not be echoed to the applicant.
    response = owner.post(path, data={'version': '1', 'comment': 'Own text',
                                      'resolution': 'Staff-only-field', 'assignee_id': '4'})
    assert response.status_code == 409 and 'Own text' in response.text
    assert 'Staff-only-field' not in response.text and 'user4' not in response.text
    response = owner.post(path, data={'version': '1', 'comment': 'a' * 10000 + 'oversize-marker'})
    assert response.status_code == 409 and 'только первые 10 000 символов' in response.text
    assert 'oversize-marker' not in response.text
    with app.app_context():
        ticket = Ticket.query.one()
        assert ticket.status == 'new' and ticket.assignee_id is None and ticket.spent_minutes == 0
        assert TicketEvent.query.count() == 2
        assert TicketAttachment.query.count() == 0
