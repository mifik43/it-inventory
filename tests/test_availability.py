import re
from datetime import timedelta

from models import (Device, DeviceMonitor, DeviceOutage, ModuleSettings, Ticket, TicketEvent,
                    TicketNotification, db)
from templates.availability.routes import availability_bp, down_count
from templates.availability.service import check_timeouts, utcnow
from tests.test_sites import app, login

import pytest

ROOT = '/monitoring/devices/'
PATH = ROOT + '1'


@pytest.fixture
def admin(app):
    app.register_blueprint(availability_bp)
    client = login(app)
    assert client.get(PATH).status_code == 200
    return client


def configure(client, action='create', **params):
    with client.session_transaction() as state:
        csrf = state['browser_csrf_token']
    return client.post(PATH, data={'csrf_token': csrf, 'action': action, 'minutes': 5, **params})


def key(response):
    assert response.status_code == 200
    return re.search(r'id="monitor-token">([\w-]+)</code>', response.text)[1]


def signal(app, token, state='up', **extra):
    return app.test_client().post(ROOT + 'signal', headers={'Authorization': 'Bearer ' + token},
                                  json={'state': state, **extra})


def test_monitoring_scope_credentials_and_permissions(app, admin):
    assert app.test_client().get(ROOT).status_code == 403
    assert admin.get(ROOT + '2').status_code == 404
    assert 'Router2' not in admin.get(ROOT).text
    assert admin.post(PATH, data={'action': 'create'}).status_code == 400
    assert configure(admin, minutes=1441).status_code == 400
    token = key(configure(admin))
    assert token not in admin.get(PATH).text
    with app.app_context():
        assert token != DeviceMonitor.query.one().token_hash
    reader = login(app, 3)
    assert 'Настройки' not in reader.get(PATH).text
    assert configure(reader, 'stop').status_code == 403
    assert signal(app, 'x' * 43).status_code == 401
    assert signal(app, token, 'unknown').status_code == 400
    assert signal(app, token, device_id=2).status_code == 400
    assert signal(app, token).status_code == 204
    assert 'Router1' in admin.get(ROOT + '?view=up&q=Router').text
    assert 'Router1' not in admin.get(ROOT + '?view=off').text
    new = key(configure(admin, 'rotate'))
    assert signal(app, token).status_code == 401
    assert signal(app, new).status_code == 204
    assert admin.post('/edit_device/1', data={'organization_id': 2}).status_code == 409
    assert configure(admin, 'stop').status_code == 302
    assert signal(app, new).status_code == 401


def test_monitor_outage_helpdesk_recovery_and_deduplication(app, admin):
    admin.post('/sites/1/links/devices', data={'resource_id': 1, 'action': 'link'})
    token = key(configure(admin, auto_ticket='1', minutes=0))
    assert 'Ожидаем сигнал' in admin.get('/sites/1').text
    for _ in range(2):
        assert signal(app, token, 'down').status_code == 204
    assert 'Нет связи' in admin.get('/sites/1').text
    assert 'Router1' in admin.get(ROOT + '?view=down').text
    with app.app_context():
        monitor = DeviceMonitor.query.one()
        assert monitor.deadline is None and monitor.state == 'down'
        ticket = Ticket.query.one()
        assert (ticket.site_id, ticket.device_id, ticket.organization_id, ticket.priority) == (1, 1, 1, 'high')
        assert ticket.response_due_at - ticket.created_at == timedelta(hours=1)
        assert DeviceOutage.query.one().ticket_id == ticket.id
        assert TicketEvent.query.one().source == 'monitoring'
        assert TicketNotification.query.one().user_id == 1
    assert 'Мониторинг устройств' in admin.get('/helpdesk/1').text
    assert 'Заявка №1' in admin.get(PATH).text
    assert 'Заявка №1' not in login(app, 3).get(PATH).text
    with app.test_request_context('/'):
        from flask import g
        from templates.roles.permissions import Permissions as P
        g._cached_permissions = [P.devices_read, P.monitoring_read]
        assert down_count([1]) == 1 and down_count([2]) == 0
    assert signal(app, token).status_code == 204
    assert signal(app, token).status_code == 204
    assert 'Связь восстановлена' in admin.get('/helpdesk/1').text
    assert 'На связи' in admin.get('/sites/1').text
    with app.app_context():
        assert Ticket.query.one().status == 'new'
        assert TicketEvent.query.count() == 2
        assert DeviceOutage.query.one().ended_at
    assert signal(app, token, 'down').status_code == 204
    assert configure(admin, 'stop').status_code == 302
    with app.app_context():
        assert Ticket.query.count() == 1 and DeviceOutage.query.count() == 2
        assert DeviceOutage.query.filter_by(stopped=True).one().ended_at


def test_timeout_and_module_gates(app, admin):
    token = key(configure(admin, auto_ticket='1'))
    assert signal(app, token).status_code == 204
    with app.app_context():
        monitor = DeviceMonitor.query.one()
        assert monitor.deadline - monitor.last_signal == timedelta(minutes=5)
        assert check_timeouts() == 0
        monitor.deadline = utcnow() - timedelta(seconds=1)
        db.session.add(ModuleSettings(module_key='monitoring', display_name='M', is_enabled=False))
        db.session.commit()
        assert check_timeouts() == 0
    assert signal(app, token).status_code == admin.get(PATH).status_code == 404
    with app.app_context():
        ModuleSettings.query.filter_by(module_key='monitoring').one().is_enabled = True
        db.session.add(ModuleSettings(module_key='helpdesk', display_name='H', is_enabled=False))
        db.session.commit()
        assert check_timeouts() == 1 and check_timeouts() == 0
        assert DeviceOutage.query.one().reason == 'timeout' and Ticket.query.count() == 0
    assert signal(app, token).status_code == 204
    assert 'Истёк срок' in admin.get(PATH).text
    with app.app_context():
        db.session.get(Device, 1).organization_id = 2
        db.session.commit()
    assert signal(app, token).status_code == 401
    assert 'Истёк срок' not in login(app, 1, 2).get(PATH).text


def test_sender_uses_https_and_does_not_follow_redirects(tmp_path, monkeypatch):
    from http.client import HTTPException
    from unittest.mock import Mock
    from scripts import device_signal

    token_file = tmp_path / 'token'
    token_file.write_text('a' * 43 + '\n')
    connection = Mock()
    monkeypatch.setattr(device_signal, 'HTTPSConnection', connection)
    with pytest.raises(ValueError):
        device_signal.send_signal('http://inventory.example', token_file, 'up')
    connection.assert_not_called()
    connection.return_value.getresponse.return_value.status = 302
    with pytest.raises(HTTPException):
        device_signal.send_signal('https://inventory.example:8443', token_file, 'up')
    connection.assert_called_once_with('inventory.example', 8443, timeout=10)
    connection.return_value.request.assert_called_once_with(
        'POST', '/monitoring/devices/signal', body='{"state": "up"}',
        headers={'Authorization': 'Bearer ' + 'a' * 43, 'Content-Type': 'application/json'})
    connection.return_value.close.assert_called_once()
