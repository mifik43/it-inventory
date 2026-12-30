import re
from datetime import timedelta

import pytest

from models import (
    Device,
    DeviceMonitor,
    DeviceOutage,
    ModuleSettings,
    Ticket,
    TicketEvent,
    TicketNotification,
    db,
)
from templates.availability.routes import availability_bp, down_count
from templates.availability.service import check_timeouts, utcnow
from tests.test_sites import app as app  # shared isolated fixture
from tests.test_sites import login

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


def test_agent_setup_instructions_are_safe_and_mode_specific(app, admin):
    app.config['PUBLIC_ORIGIN'] = 'https://inventory-fixture.example:8443/'
    admin.environ_base['HTTP_ORIGIN'] = 'https://inventory-fixture.example:8443'
    response = configure(admin)
    secret = key(response)
    assert 'python3 device_signal.py --save-token device-1.token' in response.text
    assert 'https://inventory-fixture.example:8443' in response.text
    assert 'https://inventory.example device.token' not in response.text
    assert response.text.count(secret) == 1
    assert '--inventory' in response.text and 'компьютера агента' in response.text
    detail = admin.get(PATH, headers={'X-Forwarded-Host': 'other.invalid', 'X-Forwarded-Proto': 'https'}).text
    assert 'other.invalid' not in detail and secret not in detail
    assert 'https://inventory-fixture.example:8443' in detail
    # Malformed/unconfigured/HTTP origins never become executable examples or
    # fall back to request/proxy host. The placeholder is deliberately invalid.
    for bad in (None, 'http://inventory-fixture.example', "https://evil.invalid' ; x",
                'https://inventory-fixture.example:0', 'https://user:pass@inventory-fixture.example',
                'https://inventory-fixture.example/path', 'https://inventory-fixture.example?x=y'):
        app.config['PUBLIC_ORIGIN'] = bad
        detail = admin.get(PATH, headers={'X-Forwarded-Host': 'other.invalid'}).text
        assert 'HTTPS_АДРЕС_САЙТА' in detail and 'доверенный HTTPS-адрес' in detail
        if bad:
            assert bad not in detail.replace('https://inventory-fixture.example', '')
        assert 'other.invalid' not in detail
    assert 'device_signal.py' not in login(app, 3).get(PATH).text
    assert login(app, 3).get(ROOT+'device_signal.py').status_code == 403
    assert admin.get(ROOT+'2').status_code == 404


def test_agent_origin_never_uses_request_or_forwarded_host(app):
    from templates.availability.routes import configured_agent_origin

    with app.test_request_context('/', base_url='https://untrusted.invalid',
                                  headers={'X-Forwarded-Host': 'proxy.invalid'}):
        for value, expected in (
                ('HTTPS://INVENTORY-FIXTURE.EXAMPLE:443/', 'https://inventory-fixture.example'),
                ('https://[2001:db8::1]:8443/', 'https://[2001:db8::1]:8443'),
                (None, None), ('https://bad.invalid" ; echo', None),
                ('https://inventory-fixture.example:99999', None)):
            app.config['PUBLIC_ORIGIN'] = value
            assert configured_agent_origin() == expected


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
        assert ticket.resolution_due_at - ticket.created_at == timedelta(hours=8)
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
        assert Ticket.query.count() == 2 and DeviceOutage.query.count() == 2
        ticket = Ticket.query.order_by(Ticket.id.desc()).first()
        assert ticket.resolution_due_at == ticket.created_at + timedelta(hours=8)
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


def test_incident_center_scope_filter_ticket_and_duration(app, admin):
    path = ROOT + 'incidents'
    token = key(configure(admin, auto_ticket='1', minutes=0))
    assert signal(app, token, 'down').status_code == 204
    with app.app_context():
        now = utcnow()
        DeviceOutage.query.one().started_at = now - timedelta(days=10)
        db.session.add_all([
            DeviceOutage(device_id=2, organization_id=2, started_at=now, reason='reported'),
            DeviceOutage(device_id=1, organization_id=1, started_at=now - timedelta(days=100),
                         ended_at=now - timedelta(days=99), reason='reported'),
        ])
        db.session.commit()
    assert app.test_client().get(path).status_code == 403
    response = admin.get(path + '?days=7&view=active')
    assert response.status_code == 200 and 'Router1' in response.text and 'Router2' not in response.text
    assert '10 д' in response.text and 'Заявка №1' in response.text
    assert 'Заявка №1' not in login(app, 3).get(path).text
    assert 'Router2' in login(app, 1, 'all').get(path).text
    assert 'Router1' not in admin.get(path + '?view=recovered').text
    assert 'Router1' not in admin.get(path + '?q=Router2').text
    assert admin.get(path + '?days=1').status_code == 400
    assert signal(app, token, 'up').status_code == 204
    assert 'Router1' in admin.get(path + '?days=7&view=recovered').text
    assert 'Router1' not in admin.get(path + '?view=active').text


def test_office_tcp_agent_uses_one_local_target_no_credentials(monkeypatch):
    from unittest.mock import MagicMock

    from scripts import device_signal

    sock = MagicMock()
    monkeypatch.setattr(device_signal.socket, 'socket', sock)
    assert device_signal.tcp_state('192.0.2.179', 22, '192.0.2.0/24') == 'up'
    conn = sock.return_value.__enter__.return_value
    conn.settimeout.assert_called_once_with(2.0)
    conn.connect.assert_called_once_with(('192.0.2.179', 22))
    conn.send.assert_not_called()
    conn.connect.side_effect = TimeoutError()
    assert device_signal.tcp_state('192.0.2.179', 22, '192.0.2.0/24') == 'down'
    for host, port, network in [('198.51.100.156', 22, '192.0.2.0/24'),
                                ('127.0.0.1', 22, '127.0.0.0/8'),
                                ('192.0.2.255', 22, '192.0.2.0/24'),
                                ('169.254.169.254', 80, '169.254.0.0/16'),
                                ('router.example', 22, '192.0.2.0/24'),
                                ('192.0.2.179', 0, '192.0.2.0/24'),
                                ('192.0.2.179', 22, '0.0.0.0/0')]:
        with pytest.raises(ValueError):
            device_signal.tcp_state(host, port, network)
    assert sock.call_count == 2


def test_postgres_incident_center_full_app(logged_in_admin):
    from models import Organization

    client = logged_in_admin
    now = utcnow()
    org1, org2 = Organization(name='Test office A'), Organization(name='Test office B')
    db.session.add_all([org1, org2])
    db.session.flush()
    device_a = Device(name='Synthetic incident A', type='router', location='Desk',
                      organization_id=org1.id)
    device_b = Device(name='Synthetic incident B', type='router', location='Desk',
                      organization_id=org2.id)
    db.session.add_all([device_a, device_b])
    db.session.flush()
    db.session.add_all([
        DeviceOutage(device_id=device_a.id, organization_id=org1.id, started_at=now,
                     reason='reported'),
        DeviceOutage(device_id=device_b.id, organization_id=org2.id, started_at=now,
                     reason='reported'),
    ])
    db.session.commit()
    with client.session_transaction() as state:
        state['current_org_id'] = org1.id
    response = client.get(ROOT + 'incidents')
    assert response.status_code == 200 and 'Synthetic incident A' in response.text
    assert 'Synthetic incident B' not in response.text
    with client.session_transaction() as state:
        state['current_org_id'] = 'all'
    response = client.get(ROOT + 'incidents?view=active')
    assert response.status_code == 200 and 'Synthetic incident B' in response.text


def test_manual_incident_ticket_is_scoped_idempotent_and_requires_open_outage(app, admin):
    token = key(configure(admin, minutes=0))
    assert signal(app, token, 'down').status_code == 204
    with app.app_context():
        now = utcnow()
        local = DeviceOutage.query.one()
        local_id = local.id
        db.session.add(DeviceOutage(device_id=2, organization_id=2, started_at=now, reason='reported'))
        db.session.commit()
        foreign_id = DeviceOutage.query.filter_by(device_id=2).one().id
    assert 'Создать заявку' in admin.get(ROOT + 'incidents').text
    assert 'Создать заявку' not in login(app, 3).get(ROOT + 'incidents').text
    with admin.session_transaction() as state:
        csrf = state['browser_csrf_token']
    path = ROOT + f'incidents/{local_id}/ticket'
    assert admin.post(path).status_code == 400
    assert login(app, 3).post(path, data={'csrf_token': csrf}).status_code == 403
    assert admin.post(ROOT + f'incidents/{foreign_id}/ticket', data={'csrf_token': csrf}).status_code == 404
    first = admin.post(path, data={'csrf_token': csrf})
    second = admin.post(path, data={'csrf_token': csrf})
    assert first.status_code == second.status_code == 302 and first.location == second.location
    with app.app_context():
        assert Ticket.query.count() == TicketEvent.query.count() == 1
        assert TicketEvent.query.one().author_id == 1
    assert signal(app, token).status_code == 204
    assert admin.post(path, data={'csrf_token': csrf}).location == first.location
    # A recovered episode that was never linked cannot produce a retrospective ticket.
    assert signal(app, token, 'down').status_code == signal(app, token, 'up').status_code == 204
    with app.app_context():
        ended_id = DeviceOutage.query.filter_by(device_id=1, ticket_id=None).one().id
    assert admin.post(ROOT + f'incidents/{ended_id}/ticket', data={'csrf_token': csrf}).status_code == 409


def test_incident_escalations_are_internal_once_and_recovery_history_preserved(app, admin):
    from models import Permission, Role, User, UserRole
    from templates.availability.service import SLA_ESCALATIONS, check_escalations

    token = key(configure(admin, auto_ticket='1', minutes=0))
    assert signal(app, token, 'down').status_code == 204
    with app.app_context():
        # Add eligible support in the same organization and an unrelated tenant.
        role = Role(name='incident-handler', permissions=Permission.query.filter_by(name='helpdesk_manage').all())
        db.session.add(role)
        db.session.flush()
        db.session.add_all([User(id=20, username='LocalHandler', password_hash='unused', organization_id=1),
                            User(id=21, username='OtherHandler', password_hash='unused', organization_id=2)])
        db.session.flush()
        db.session.add_all([UserRole(user_id=20, role_id=role.id), UserRole(user_id=21, role_id=role.id)])
        ticket = Ticket.query.one()
        ticket.assignee_id = 20
        now = utcnow()
        ticket.response_due_at = now - timedelta(minutes=1)
        ticket.resolution_due_at = now - timedelta(minutes=1)
        # Ordinary helpdesk tickets must not be escalated by the availability worker.
        db.session.add(Ticket(organization_id=1, title='Unrelated ticket', description='Fixture', priority='high',
                              created_at=now, updated_at=now, response_due_at=now-timedelta(minutes=1),
                              resolution_due_at=now-timedelta(minutes=1)))
        db.session.commit()
        assert check_escalations(now) == 2
        assert check_escalations(now) == 0
        events = TicketEvent.query.filter(TicketEvent.changes.in_(SLA_ESCALATIONS.values())).all()
        assert len(events) == 2 and {event.ticket_id for event in events} == {ticket.id}
        for event in events:
            assert {n.user_id for n in TicketNotification.query.filter_by(event_id=event.id)} == {1, 20}
        ticket.status = 'closed'
        ticket.resolved_at = ticket.closed_at = now
        db.session.commit()
        ticket_id = ticket.id
    # Recovery after a manual close remains in the audit trail without reopening.
    assert signal(app, token).status_code == 204
    assert signal(app, token).status_code == 204
    with app.app_context():
        recovery = TicketEvent.query.filter_by(ticket_id=ticket_id, changes='Связь восстановлена').one()
        assert db.session.get(Ticket, ticket_id).status == 'closed'
        assert {n.user_id for n in TicketNotification.query.filter_by(event_id=recovery.id)} == {20}
        assert check_escalations() == 0
    assert 'SLA: просрочен первый ответ' in admin.get(f'/helpdesk/{ticket_id}').text


def test_recovery_history_survives_disabled_helpdesk(app, admin):
    token = key(configure(admin, auto_ticket='1', minutes=0))
    assert signal(app, token, 'down').status_code == 204
    with app.app_context():
        db.session.add(ModuleSettings(module_key='helpdesk', display_name='H', is_enabled=False))
        db.session.commit()
    assert signal(app, token).status_code == 204
    with app.app_context():
        recovery = TicketEvent.query.filter_by(changes='Связь восстановлена').one()
        assert TicketNotification.query.filter_by(event_id=recovery.id).count() == 0
        assert DeviceOutage.query.one().ended_at is not None
