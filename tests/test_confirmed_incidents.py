"""Only synthetic local fixtures; no real KKM IP or provider communications."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text

from models import (
    SITE_LINKS,
    KKMAllowedDestination,
    KKMIncident,
    KKMIncidentWatch,
    Organization,
    ProviderOutage,
    ProviderOutageTicket,
    Role,
    Site,
    Ticket,
    TicketEvent,
    User,
    UserRole,
    db,
)
from templates.availability.service import utcnow
from templates.kkm import incident_automation, incident_evidence, kkm_service
from templates.kkm.kkm_config import edit_objects
from tests.test_migrations import migration_database as migration_database
from tests.test_sites import app as app
from tests.test_sites import login

FIXTURE = dict(id='synthetic-register', name='Test register', city='Test city',
               host='192.168.10.55', port=50578, user='fixture-user', password='fixture-secret', scheme='https')
KKM_PATH = '/kkm/incidents'
ISP_PATH = '/sites/provider-outages'


def setup_kkm():
    with edit_objects() as objects:
        objects.append(dict(FIXTURE))
    db.session.execute(SITE_LINKS['kkm'].insert().values(site_id=1, resource_id=FIXTURE['id']))
    db.session.add(KKMAllowedDestination(network='192.168.10.55/32', port=50578))
    db.session.commit()


def csrf(client, path):
    assert client.get(path).status_code == 200
    with client.session_transaction() as state:
        return state['browser_csrf_token']


def configure_kkm(client, op='enable', token=None):
    if token is None:
        token = csrf(client, KKM_PATH)
    return client.post(KKM_PATH+'/configure', data=dict(object_id=FIXTURE['id'], action=op, csrf_token=token))


def measure(state, at, obj=None):
    incident_automation.record_observation(obj or FIXTURE, state, at, at+timedelta(seconds=1))


def test_kkm_config_scope_and_confirmation(app):
    with app.app_context():
        setup_kkm()
        now = utcnow()
        measure('down', now)
        measure('down', now+timedelta(minutes=2))
        assert not KKMIncident.query.count()
    admin = login(app)
    token = csrf(admin, KKM_PATH)
    assert 'Test register' in admin.get(KKM_PATH).text
    assert 'fixture-secret' not in admin.get(KKM_PATH).text
    assert configure_kkm(admin, token='bad').status_code == 403
    assert configure_kkm(login(app, 3), token=token).status_code == 403
    assert configure_kkm(login(app, org=2)).status_code == 409
    with app.app_context():
        db.session.execute(SITE_LINKS['kkm'].insert().values(site_id=2, resource_id=FIXTURE['id']))
        db.session.commit()
    assert configure_kkm(admin).status_code == 409
    with app.app_context():
        db.session.execute(SITE_LINKS['kkm'].delete().where(SITE_LINKS['kkm'].c.site_id == 2))
        db.session.commit()
    assert configure_kkm(admin).status_code == 303
    with app.app_context():
        watch = KKMIncidentWatch.query.one()
        configured = watch.configured_at
        now = configured + timedelta(seconds=1)
        measure('down', now)
        measure('down', now+timedelta(seconds=2))
        assert KKMIncident.query.count() == Ticket.query.count() == 0
        # An unknown response breaks the confirmation streak.
        measure('unknown', now+timedelta(minutes=2))
        measure('down', now+timedelta(minutes=3))
        measure('down', now+timedelta(minutes=5))
        assert KKMIncident.query.count() == Ticket.query.count() == 1
        measure('down', now+timedelta(minutes=7))
        measure('down', now+timedelta(minutes=8))
        incident = KKMIncident.query.one()
        ticket = Ticket.query.one()
        assert (ticket.organization_id, ticket.site_id, incident.ticket_id) == (1, 1, ticket.id)
        assert 'fixture-secret' not in ticket.description
        assert incident.ended_at is None
        measure('down', now+timedelta(minutes=6))  # late result cannot overwrite
        measure('up', now+timedelta(minutes=9))
        assert incident.ended_at and ticket.status == 'new'
        assert TicketEvent.query.filter_by(source='kkm_monitoring').count() == 2
        measure('down', now+timedelta(minutes=10))
        measure('down', now+timedelta(minutes=12))
        assert KKMIncident.query.count() == Ticket.query.count() == 2
    assert 'Заявка №' in admin.get(KKM_PATH).text and 'Эпизодов объекта за период: 2' in admin.get(KKM_PATH).text
    assert 'Мониторинг ККМ' in admin.get('/helpdesk/1').text
    assert 'Test register' not in login(app, org=2).get(KKM_PATH).text
    assert configure_kkm(admin, op='disable').status_code == 303
    with app.app_context():
        assert not KKMIncidentWatch.query.count()
        assert KKMIncident.query.filter_by(stopped=True).count() == 1
        assert Ticket.query.filter_by(status='new').count() == 2


def test_fresh_actual_kkm_poll_not_cached_or_auth_failure(app, monkeypatch):
    with app.app_context():
        setup_kkm()
    client = login(app)
    assert configure_kkm(client).status_code == 303
    now = utcnow()+timedelta(seconds=2)
    from templates.availability import service
    clock = [now]
    monkeypatch.setattr(service, 'utcnow', lambda: clock[0])
    monkeypatch.setattr(kkm_service, 'record_snapshot', lambda *args: None)
    monkeypatch.setattr(kkm_service, 'DEVICES_TOPOLOGY_CACHE', {})
    monkeypatch.setattr(kkm_service, 'save_devices_cache', lambda *_: None)
    kkm_service.invalidate_poll_cache()
    reply = [401]
    requests = []

    def synthetic(*args, **kwargs):
        requests.append(1)
        if reply[0] == 'timeout':
            raise httpx.ConnectTimeout('test only')
        return httpx.Response(reply[0], json={'error': 'synthetic auth failure'})

    monkeypatch.setattr(kkm_service, 'equipment_request', synthetic)
    path = '/kkm/api/object/'+FIXTURE['id']+'/status?force=true'
    assert client.get(path).status_code == 200
    kkm_service.invalidate_poll_cache()  # second real poll, not same cache
    clock[0] += timedelta(minutes=2)
    assert client.get(path).status_code == 200
    with app.app_context():
        assert KKMIncident.query.count() == 0
    reply[0] = 'timeout'
    clock[0] += timedelta(minutes=2)
    kkm_service.invalidate_poll_cache()
    assert client.get(path).status_code == 200
    count = len(requests)
    clock[0] += timedelta(minutes=2)
    assert client.get(path).json['cached'] is True
    assert len(requests) == count
    with app.app_context():
        assert KKMIncident.query.count() == 0
    kkm_service.invalidate_poll_cache()
    assert client.get(path).status_code == 200
    with app.app_context():
        assert KKMIncident.query.count() == Ticket.query.count() == 1
    kkm_service.invalidate_poll_cache()


def test_kkm_changed_registry_revocation_and_stale_observation(app):
    with app.app_context():
        setup_kkm()
    admin = login(app)
    assert configure_kkm(admin).status_code == 303
    with app.app_context():
        now = utcnow()+timedelta(seconds=2)
        measure('down', now)
    # A rotated/changed registry binding invalidates both prior and in-flight evidence.
    changed = dict(FIXTURE, name='Changed register')
    with app.app_context():
        with edit_objects() as objects:
            objects[:] = [changed]
        measure('down', now+timedelta(minutes=2), obj=changed)
        assert KKMIncident.query.count() == Ticket.query.count() == KKMIncidentWatch.query.count() == 0
    assert configure_kkm(admin).status_code == 303
    assert admin.post('/sites/1/links/kkm', data={'resource_id': FIXTURE['id'], 'action': 'unlink'}).status_code == 409
    assert admin.post('/sites/1/archive', data={'archived': '1'}).status_code == 409


def test_provider_confirmation_creates_exactly_one_ticket_and_retains_history(app):
    client = login(app)
    token = csrf(client, ISP_PATH)
    assert client.post(ISP_PATH+'/2/automation', data={'csrf_token': token, 'action': 'enable'}).status_code == 404
    assert client.post(ISP_PATH+'/1/automation', data={'csrf_token': token, 'action': 'enable'}).status_code == 303
    now = utcnow().replace(second=0, microsecond=0)
    started = (now-timedelta(minutes=20)).isoformat(timespec='minutes')
    payload = dict(csrf_token=token, request_key=str(uuid4()), started_at=started, cause='unknown')
    assert client.post(ISP_PATH+'/1/open', data=payload).status_code == 303
    with app.app_context():
        row = ProviderOutage.query.one()
        oid = row.id
        assert Ticket.query.count() == 0
    confirm = dict(csrf_token=token, cause='provider_confirmed', evidence='yes')
    assert client.post(ISP_PATH+f'/{oid}/confirm', data={**confirm, 'evidence': ''}).status_code == 400
    assert client.post(ISP_PATH+f'/{oid}/confirm', data=confirm).status_code == 303
    assert client.post(ISP_PATH+f'/{oid}/confirm', data=confirm).status_code == 303
    with app.app_context():
        assert ProviderOutageTicket.query.count() == Ticket.query.count() == 1
        ticket = Ticket.query.one()
        assert ticket.organization_id == 1 and ticket.status == 'new'
    assert 'Заявка №1' in client.get(ISP_PATH).text
    assert 'Заявка №1' not in login(app, org=2).get(ISP_PATH).text
    assert 'Заявка №1' not in login(app, 3).get(ISP_PATH).text
    assert 'Журнал интернет-каналов' in client.get('/helpdesk/1').text
    assert client.post(ISP_PATH+f'/{oid}/close', data={
        'csrf_token': token, 'cause': 'unknown', 'ended_at': now.isoformat(timespec='minutes')}).status_code == 303
    with app.app_context():
        assert Ticket.query.one().status == 'new'
        assert TicketEvent.query.filter_by(source='provider_monitoring').count() == 2
        from templates.availability.service import check_escalations
        ticket = Ticket.query.one()
        ticket.response_due_at = ticket.resolution_due_at = now-timedelta(minutes=1)
        db.session.commit()
        assert check_escalations(now) == 2
        assert check_escalations(now) == 0
        assert TicketEvent.query.filter_by(source='incident_sla').count() == 2


def test_disabled_and_reapproved_network_does_not_confirm_stale_failure(app):
    with app.app_context():
        setup_kkm()
    assert configure_kkm(login(app)).status_code == 303
    with app.app_context():
        now = utcnow()+timedelta(seconds=2)
        measure('down', now)
        KKMAllowedDestination.query.delete()
        db.session.commit()
        measure('down', now+timedelta(minutes=2))
        assert KKMIncident.query.count() == 0
        db.session.add(KKMAllowedDestination(network='192.168.10.55/32', port=50578))
        db.session.commit()
        measure('down', now+timedelta(minutes=3))
        assert KKMIncident.query.count() == 0
        measure('down', now+timedelta(minutes=5))
        assert KKMIncident.query.count() == Ticket.query.count() == 1


def test_new_device_monitor_waits_for_first_signal(app):
    from models import DeviceMonitor
    from templates.availability.routes import availability_bp
    from templates.availability.service import check_timeouts
    app.register_blueprint(availability_bp)
    client = login(app)
    path = '/monitoring/devices/1'
    token = csrf(client, path)
    assert client.post(path, data={'csrf_token': token, 'action': 'create', 'minutes': 5,
                                  'auto_ticket': '1'}).status_code == 200
    with app.app_context():
        monitor = DeviceMonitor.query.one()
        assert monitor.state == 'waiting' and monitor.deadline is None
        assert check_timeouts() == 0 and Ticket.query.count() == 0


def test_tcp_agent_confirmation(monkeypatch):
    from scripts import device_signal
    states = iter(('down', 'up', 'down', 'down'))
    pauses = []
    monkeypatch.setattr(device_signal, 'tcp_state', lambda *_: next(states))
    monkeypatch.setattr(device_signal.time, 'sleep', pauses.append)
    assert device_signal.confirmed_tcp_state('192.0.2.1', 22, '192.0.2.0/24') == 'up'
    assert device_signal.confirmed_tcp_state('192.0.2.1', 22, '192.0.2.0/24') == 'down'
    assert pauses == [5, 5]


def test_transport_errors_are_not_all_outages():
    def fail(exception):
        raise exception
    with incident_evidence.observe() as evidence:
        with pytest.raises(httpx.ConnectTimeout):
            incident_evidence.read(fail, httpx.ConnectTimeout('synthetic'))
        assert evidence.state == 'down'
        with pytest.raises(httpx.PoolTimeout):
            incident_evidence.read(fail, httpx.PoolTimeout('synthetic'))
        assert evidence.state == 'unknown'
        incident_evidence.valid_reply()
        assert evidence.state == 'up'


def test_postgres_independent_workers_deduplicate_kkm(migration_database):
    from migrate_database import apply_sql_migrations
    import templates.chat.chat_models  # noqa: F401 - register runtime metadata before migrations
    from templates.kkm.kkm_routes import bluprint_kkm
    from templates.roles.database_roles import create_roles_tables

    app = migration_database
    app.config['SECRET_KEY'] = 'synthetic-incident-test'
    app.register_blueprint(bluprint_kkm)
    apply_sql_migrations(app)
    # Exercise additive migration on an existing schema with only the old tables.
    db.session.execute(text('DROP TABLE kkm_incidents, kkm_incident_watches, provider_outage_tickets, provider_outage_automation'))
    db.session.commit()
    apply_sql_migrations(app)
    create_roles_tables(db.session)
    db.session.add(Organization(id=1, name='Synthetic'))
    db.session.flush()
    db.session.add_all([Site(id=1, name='Synthetic office', organization_id=1),
                        User(id=1, username='Synthetic manager', password_hash='unused', organization_id=1)])
    db.session.flush()
    db.session.add(UserRole(user_id=1, role_id=Role.query.filter_by(name='SuperAdmin').one().id))
    db.session.commit()
    setup_kkm()
    client = login(app)
    with client.session_transaction() as state:
        state['browser_csrf_token'] = 'synthetic-csrf'
    assert configure_kkm(client, token='synthetic-csrf').status_code == 303
    db.session.expire_all()
    now = utcnow()+timedelta(seconds=2)
    measure('down', now)
    barrier = Barrier(4)

    def poll(_):
        with app.app_context():
            barrier.wait(timeout=10)
            measure('down', now+timedelta(minutes=2))

    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(poll, range(4)))
    db.session.expire_all()
    assert KKMIncident.query.count() == Ticket.query.count() == 1
    assert TicketEvent.query.filter_by(source='kkm_monitoring').count() == 1
