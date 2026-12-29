"""Plan approval, scoped monitoring deferrals and immutable audit on synthetic data."""
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier

import pytest
from jinja2 import ChoiceLoader, DictLoader

import templates.chat.chat_models  # noqa: F401 - register metadata before migration fixture
from migrate_database import apply_sql_migrations
from models import (
    AuditEvent,
    Device,
    DeviceMonitor,
    DeviceOutage,
    KKMIncident,
    ModuleSettings,
    Organization,
    Permission,
    ProviderOutage,
    ProviderOutageTicket,
    Role,
    Ticket,
    TicketEvent,
    User,
    UserRole,
    db,
)
from templates.auth.session_security import enforce_browser_security
from templates.availability import routes as availability_routes
from templates.availability.service import SLA_ESCALATIONS, check_escalations
from templates.changes import routes
from templates.changes import service as changes_service
from templates.changes.models import Change, ChangeDeferral, ChangeEvent
from templates.kkm import incident_automation
from templates.roles.database_roles import create_roles_tables
from templates.sites import provider_outages
from tests.test_confirmed_incidents import configure_kkm, measure, setup_kkm
from tests.test_migrations import migration_database as pg_migration_fixture
from tests.test_sites import app as site_app_fixture
from tests.test_sites import login

app = site_app_fixture
migration_database = pg_migration_fixture

URL = '/changes/'


def add_role(uid, org, names):
    user = User(id=uid, username=f'change-user-{uid}', password_hash='unused', organization_id=org)
    permissions = Permission.query.filter(Permission.name.in_(names)).all()
    assert {permission.name for permission in permissions} == set(names)
    role = Role(name=f'ChangeFixture-{uid}', permissions=permissions)
    db.session.add_all([user, role])
    db.session.flush()
    db.session.add(UserRole(user_id=uid, role_id=role.id))


def setup_roles():
    add_role(10, 1, ['change_read','change_manage','change_approve','devices_read','providers_read'])
    add_role(11, 1, ['change_read','change_approve'])
    add_role(12, 2, ['change_read','change_manage','change_approve','devices_read'])
    add_role(13, 1, ['change_read'])
    add_role(14, 1, ['change_read','change_manage','change_approve','devices_read'])
    add_role(15, 1, ['devices_read'])
    db.session.commit()


@pytest.fixture
def changes_app(app, monkeypatch):
    app.register_blueprint(routes.changes_bp)
    app.register_blueprint(availability_routes.availability_bp)
    with app.app_context():
        setup_roles()
    # Creation is one minute before window; exact server UTC is supplied by fixture.
    clock = [datetime.now(UTC).replace(tzinfo=None,second=0, microsecond=0)]
    monkeypatch.setattr(routes, 'utcnow', lambda: clock[0])
    monkeypatch.setattr(changes_service, 'utcnow', lambda: clock[0])
    monkeypatch.setattr(incident_automation, 'utcnow', lambda: clock[0])
    monkeypatch.setattr(availability_routes, 'utcnow', lambda: clock[0])
    monkeypatch.setattr(provider_outages, 'now_utc', lambda: clock[0])
    return app, clock


def csrf(client, path=URL):
    assert client.get(path).status_code == 200
    with client.session_transaction() as state:
        return state['browser_csrf_token']


def form(client, start, end, assets=None, **extra):
    return {'csrf_token': csrf(client), 'title': 'Fixture maintenance', 'risk': 'medium',
            'risk_reason': 'Synthetic risk', 'impact': 'Synthetic outage',
            'plan': 'Synthetic implementation', 'rollback_plan': 'Synthetic rollback',
            'window_start': start.strftime('%Y-%m-%dT%H:%M'), 'window_end': end.strftime('%Y-%m-%dT%H:%M'),
            'checklist': 'Backup\nRestore service', 'assets': assets or ['device:1'], **extra}


def create(client, clock, assets=None, **extra):
    result = client.post(URL+'new', data=form(client, clock+timedelta(minutes=1),
                                              clock+timedelta(minutes=10), assets, **extra))
    assert result.status_code == 303, result.text
    return int(result.location.rsplit('/',1)[1])


def action(client, ident, op, revision, **extra):
    # The migration fixture intentionally holds an outer app context. Give
    # each distinct HTTP actor its own context (as on the running app), rather
    # than sharing Flask g's cached permissions between different clients.
    with client.application.app_context():
        return client.post(f'{URL}{ident}/action', data={'csrf_token': csrf(client), 'action': op,
                                                        'revision': revision, **extra})


def start_change(manager, approver, clock, assets=None):
    change_id = create(manager, clock[0], assets)
    assert action(manager, change_id, 'submit', 1).status_code == 303
    assert action(approver, change_id, 'approve', 2).status_code == 303
    assert action(manager, change_id, 'start', 3).status_code == 409
    clock[0] += timedelta(minutes=2)
    assert action(manager, change_id, 'start', 3).status_code == 303
    return change_id


def signal(app, token, state='down'):
    return app.test_client().post('/monitoring/devices/signal', json={'state': state},
                                  headers={'Authorization': 'Bearer '+token})


def monitor(device_id, org_id, token):
    db.session.add(DeviceMonitor(device_id=device_id, organization_id=org_id,
                                 token_hash=availability_routes.digest(token), timeout_minutes=5, auto_ticket=True))


def test_scoped_plan_and_independent_approval(changes_app):
    app, clock = changes_app
    mgr, approver, foreign, reader = login(app,10), login(app,11), login(app,12,2), login(app,13)
    assert app.test_client().get(URL).status_code in (401,403)
    assert login(app,15).get(URL).status_code == 403
    assert 'выберите конкретную организацию' in login(app,1,'all').get(URL).text.lower()
    assert login(app,1,'all').get(URL+'new').status_code == 403
    assert reader.get(URL).status_code == 200
    assert reader.get(URL+'new').status_code == 403
    assert mgr.post(URL+'new', data={'csrf_token':'wrong'}).status_code == 403
    bad = form(mgr, clock[0],clock[0]+timedelta(minutes=5), ['device:2'])
    assert mgr.post(URL+'new', data=bad).status_code == 404
    for extra in ({'window_end':'2099-12-01T10:00'}, {'window_start':'not utc'},
                  {'checklist':'\n'.join('x'+str(i) for i in range(31))},
                  {'checklist':'one\none'}, {'risk':'unexpected'}):
        bad = form(mgr, clock[0],clock[0]+timedelta(minutes=5), **extra)
        assert mgr.post(URL+'new', data=bad).status_code == 400
    ident = create(mgr, clock[0], status='approved', approved_by='10', organization_id='2')
    assert foreign.get(f'{URL}{ident}').status_code == 404
    assert foreign.post(f'{URL}{ident}/action', data={'csrf_token':csrf(foreign),'action':'approve','revision':'1'}).status_code == 404
    assert 'Fixture maintenance' in mgr.get(f'{URL}{ident}').text
    assert mgr.get(f'{URL}{ident}/edit').status_code == 200
    assert 'Router2' not in mgr.get(URL+'new').text
    assert action(approver, ident, 'approve', 1).status_code == 409
    assert action(mgr, ident, 'submit', 1).status_code == 303
    assert action(mgr, ident, 'approve', 2).status_code == 403
    assert action(reader, ident, 'approve', 2).status_code == 403
    assert mgr.get(f'{URL}{ident}/edit').status_code == 409
    assert action(approver, ident, 'approve', 2).status_code == 303
    assert action(approver, ident, 'approve', 2).status_code == 409
    assert action(mgr, ident, 'start', 3).status_code == 409
    clock[0] += timedelta(minutes=2)
    assert action(mgr, ident, 'start', 3).status_code == 303
    assert action(mgr, ident, 'complete', 4, note='Done').status_code == 409
    assert action(mgr, ident, 'check', 4, check='0', done='yes').status_code == 303
    assert action(mgr, ident, 'check', 5, check='1', done='yes').status_code == 303
    assert action(mgr, ident, 'complete', 6, note='Restored').status_code == 303
    with app.app_context():
        change = db.session.get(Change, ident)
        assert change.status == 'completed' and change.organization_id == 1
        assert change.creator_id == 10 and change.approved_by == 11
        assert change.started_at == change.ended_at == clock[0]
        events = ChangeEvent.query.filter_by(change_id=ident).order_by(ChangeEvent.id).all()
        assert [x.action for x in events] == ['create','submit','approve','start','check','check','complete']
        assert AuditEvent.query.filter_by(resource='change',record_id=ident).count() == len(events)
        assert events[2].snapshot['rollback_plan'] == 'Synthetic rollback'
        db.session.add(ModuleSettings(module_key='changes', display_name='Changes', is_enabled=False))
        db.session.commit()
    assert mgr.get(URL).status_code == 404


def test_device_observations_retained_and_deferred_ticket_catches_up(changes_app):
    app, clock = changes_app
    mgr, approver = login(app,10), login(app,11)
    token1, token2, token3 = 'a'*43, 'b'*43, 'c'*43
    with app.app_context():
        db.session.add(Device(id=3, name='Unplanned device', type='router',location='Desk',organization_id=1))
        db.session.flush()
        monitor(1,1,token1); monitor(2,2,token2); monitor(3,1,token3)
        db.session.commit()
    ident = create(mgr, clock[0])
    assert action(mgr,ident,'submit',1).status_code == 303
    assert action(approver,ident,'approve',2).status_code == 303
    # Approved but unstarted is not a blackout.
    assert signal(app,token1).status_code == 204
    with app.app_context():
        assert Ticket.query.count() == 1 and ChangeDeferral.query.count() == 0
    assert signal(app,token1,'up').status_code == 204
    clock[0] += timedelta(minutes=2)
    assert action(mgr,ident,'start',3).status_code == 303
    clock[0] += timedelta(minutes=1)
    assert signal(app,token1).status_code == 204
    assert signal(app,token2).status_code == 204
    assert signal(app,token3).status_code == 204
    with app.app_context():
        outage = DeviceOutage.query.filter_by(device_id=1,ended_at=None).one()
        assert outage.ticket_id is None and DeviceMonitor.query.get(1).state == 'down'
        assert ChangeDeferral.query.one().source_id == outage.id
        assert Ticket.query.count() == 3 and DeviceOutage.query.count() == 4
        outage_id = outage.id
    admin = login(app)
    assert 'Плановые работы' in admin.get('/monitoring/devices/').text
    assert 'Плановые работы' in admin.get('/monitoring/devices/incidents').text
    assert 'Авария продолжается' in admin.get('/monitoring/devices/incidents').text
    with app.app_context():
        check_escalations(clock[0])
        assert db.session.get(DeviceOutage,outage_id).ticket_id is None
    clock[0] += timedelta(minutes=10)
    with app.app_context():
        check_escalations(clock[0])
        check_escalations(clock[0])
        assert db.session.get(DeviceOutage,outage_id).ticket_id is not None
        assert ChangeDeferral.query.one().release_reason == 'ticket'
        assert Ticket.query.count() == 4 and DeviceOutage.query.count() == 4


def test_manual_ticket_not_blocked_but_new_planned_sla_deferred(changes_app):
    app, clock = changes_app
    mgr, approver, admin = login(app,10),login(app,11),login(app)
    token = 'a'*43
    with app.app_context():
        monitor(1,1,token)
        db.session.commit()
    ident = start_change(mgr,approver,clock)
    clock[0] += timedelta(minutes=1)
    assert signal(app,token).status_code == 204
    with app.app_context():
        outage_id = DeviceOutage.query.one().id
    assert admin.get('/monitoring/devices/incidents').status_code == 200
    with admin.session_transaction() as state:
        token_csrf = state['browser_csrf_token']
    assert admin.post(f'/monitoring/devices/incidents/{outage_id}/ticket',data={'csrf_token':token_csrf}).status_code in (302,303)
    with app.app_context():
        ticket = Ticket.query.one()
        ticket.response_due_at = ticket.resolution_due_at = clock[0]-timedelta(minutes=1)
        db.session.commit()
        assert check_escalations(clock[0]) == 0
    assert action(mgr,ident,'rollback',4,note='Synthetic rollback confirmed').status_code == 303
    with app.app_context():
        assert check_escalations(clock[0]) == 2
        assert TicketEvent.query.filter(TicketEvent.changes.in_(SLA_ESCALATIONS.values())).count() == 2
        assert Ticket.query.count() == 1


def test_provider_and_kkm_exact_binding_no_lost_outage(changes_app):
    app, clock = changes_app
    admin, approver = login(app), login(app,11)
    with app.app_context():
        setup_kkm()
    assert configure_kkm(admin).status_code == 303
    # Enable existing opt-in provider automation under its own normal policy.
    assert admin.get('/sites/provider-outages').status_code == 200
    with admin.session_transaction() as state:
        csrf_token = state['browser_csrf_token']
    from uuid import uuid4
    with app.app_context():
        from models import ProviderOutageAutomation
        db.session.add(ProviderOutageAutomation(provider_id=1,actor_id=1,organization_id=1))
        db.session.commit()
    start_change(admin,approver,clock,['provider:1','kkm:synthetic-register'])
    clock[0] += timedelta(minutes=1)
    assert admin.post('/sites/provider-outages/1/open', data={
        'csrf_token':csrf_token,'request_key':str(uuid4()),'started_at':clock[0].strftime('%Y-%m-%dT%H:%M'),
        'cause':'provider_confirmed','evidence':'yes'}).status_code in (302,303)
    with app.app_context():
        measure('down',clock[0])
        measure('down',clock[0]+timedelta(minutes=2))
        assert KKMIncident.query.count() == ProviderOutage.query.count() == 1
        assert Ticket.query.count() == 0
        assert {x.source_kind for x in ChangeDeferral.query.all()} == {'provider','kkm'}
    assert 'Плановые работы' in admin.get('/kkm/incidents').text
    assert 'Плановые работы' in admin.get('/sites/provider-outages').text
    clock[0] += timedelta(minutes=10)
    with app.app_context():
        check_escalations(clock[0])
        assert ProviderOutageTicket.query.count() == 1
        assert KKMIncident.query.one().ticket_id is None
        measure('down',clock[0]+timedelta(minutes=1))
        assert KKMIncident.query.one().ticket_id is not None
        assert Ticket.query.count() == 2


def test_preexisting_outage_sla_is_not_silenced(changes_app):
    app, clock = changes_app
    mgr, approver = login(app,10), login(app,11)
    token = 'a'*43
    with app.app_context():
        monitor(1,1,token)
        db.session.commit()
    assert signal(app,token).status_code == 204
    start_change(mgr,approver,clock)
    with app.app_context():
        ticket = Ticket.query.one()
        ticket.response_due_at = ticket.resolution_due_at = clock[0]-timedelta(minutes=1)
        db.session.commit()
        assert check_escalations(clock[0]) == 2
        assert ChangeDeferral.query.count() == 0


def test_recovery_in_window_retains_history_without_late_ticket(changes_app):
    app, clock = changes_app
    mgr, approver = login(app,10), login(app,11)
    token = 'a'*43
    with app.app_context():
        monitor(1,1,token)
        db.session.commit()
    start_change(mgr,approver,clock)
    clock[0] += timedelta(minutes=1)
    assert signal(app,token).status_code == 204
    assert signal(app,token,'up').status_code == 204
    clock[0] += timedelta(minutes=10)
    with app.app_context():
        check_escalations(clock[0])
        assert ChangeDeferral.query.one().release_reason == 'closed'
        assert DeviceOutage.query.one().ended_at is not None
        assert Ticket.query.count() == 0


def test_planned_observation_without_auto_ticket_stays_manual(changes_app):
    app, clock = changes_app
    mgr, approver, admin = login(app,10),login(app,11),login(app)
    token='a'*43
    with app.app_context():
        monitor(1,1,token)
        db.session.flush()
        db.session.get(DeviceMonitor,1).auto_ticket=False
        db.session.commit()
    start_change(mgr,approver,clock)
    clock[0] += timedelta(minutes=1)
    assert signal(app,token).status_code == 204
    assert 'Наблюдение в период плановых работ' in admin.get('/monitoring/devices/incidents').text
    clock[0] += timedelta(minutes=12)
    with app.app_context():
        check_escalations(clock[0])
        assert ChangeDeferral.query.one().auto_deferred is False
        assert Ticket.query.count() == 0


def test_postgres_migration_idempotence_and_overlapping_approvals(migration_database, monkeypatch):
    app = migration_database
    app.config['SECRET_KEY'] = 'fixture-changes'
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html':'{% block content %}{% endblock %}'}),app.jinja_loader])
    app.register_blueprint(routes.changes_bp)
    app.before_request(enforce_browser_security)
    apply_sql_migrations(app)
    # Simulate the populated application's preceding schema lacking only this
    # additive module. Recreate it from SQL, then repeat after inserts.
    from sqlalchemy import text
    db.session.execute(text('DROP TABLE itsm_change_deferrals, itsm_change_events, itsm_change_assets, itsm_changes'))
    db.session.commit()
    apply_sql_migrations(app)
    create_roles_tables(db.session)
    db.session.add_all([Organization(id=1,name='Fixture'),Organization(id=2,name='Other')])
    db.session.flush()
    db.session.add(Device(id=1,name='Router',type='router',location='Desk',organization_id=1))
    db.session.flush()
    setup_roles()
    clock = datetime.now(UTC).replace(tzinfo=None,second=0,microsecond=0)
    monkeypatch.setattr(routes,'utcnow',lambda:clock)
    manager, reviewers = login(app,10), [login(app,11),login(app,11)]
    ids = [create(manager,clock),create(manager,clock)]
    for ident in ids:
        assert action(manager,ident,'submit',1).status_code == 303
    apply_sql_migrations(app)
    assert Change.query.count() == 2 and ChangeEvent.query.count() == 4
    barrier = Barrier(2)
    def approve(index):
        barrier.wait(timeout=10)
        return action(reviewers[index],ids[index],'approve',2).status_code
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(approve,range(2)))
    assert sorted(results) == [303,409]
    db.session.expire_all()
    assert Change.query.filter_by(status='approved').count() == 1
    assert ChangeEvent.query.filter_by(action='approve').count() == 1


def test_postgres_concurrent_watchdogs_release_one_deferred_outage(migration_database, monkeypatch):
    app = migration_database
    app.config['SECRET_KEY'] = 'fixture-changes'
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html':'{% block content %}{% endblock %}'}),app.jinja_loader])
    app.register_blueprint(routes.changes_bp)
    app.register_blueprint(availability_routes.availability_bp)
    app.before_request(enforce_browser_security)
    apply_sql_migrations(app)
    create_roles_tables(db.session)
    db.session.add_all([Organization(id=1,name='Fixture'),Organization(id=2,name='Other')])
    db.session.flush()
    db.session.add(Device(id=1,name='Router',type='router',location='Desk',organization_id=1))
    db.session.flush()
    setup_roles()
    clock = [datetime.now(UTC).replace(tzinfo=None,second=0,microsecond=0)]
    monkeypatch.setattr(routes,'utcnow',lambda:clock[0])
    monkeypatch.setattr(availability_routes,'utcnow',lambda:clock[0])
    manager, reviewer = login(app,10),login(app,11)
    ident = start_change(manager,reviewer,clock)
    token = 'd'*43
    monitor(1,1,token)
    db.session.commit()
    clock[0] += timedelta(minutes=1)
    assert signal(app,token).status_code == 204
    assert Ticket.query.count() == 0
    assert ChangeDeferral.query.one().change_id == ident
    clock[0] += timedelta(minutes=10)
    barrier = Barrier(3)
    def watchdog(_):
        with app.app_context():
            barrier.wait(timeout=10)
            return check_escalations(clock[0])
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(watchdog,range(3)))
    db.session.expire_all()
    assert Ticket.query.count() == DeviceOutage.query.count() == 1
    assert ChangeDeferral.query.one().release_reason == 'ticket'

def test_missing_change_storage_never_loses_raw_monitor_observation(changes_app):
    app, clock = changes_app
    token = 'a' * 43
    with app.app_context():
        monitor(1, 1, token)
        db.session.commit()
        ChangeDeferral.__table__.drop(db.engine)
    try:
        # Even enabled, a failed/partial maintenance schema does not hide
        # actual outage signals, automatic tickets or ordinary recovery.
        assert login(app, 10).get(URL).status_code == 503
        assert signal(app, token).status_code == 204
        with app.app_context():
            outage = DeviceOutage.query.one()
            assert outage.ticket_id and outage.ended_at is None
            check_escalations(clock[0])
            db.session.add(ModuleSettings(module_key='changes', display_name='Changes', is_enabled=False))
            db.session.commit()
        assert signal(app, token, 'up').status_code == 204
        with app.app_context():
            assert DeviceOutage.query.one().ended_at is not None
            assert Ticket.query.count() == 1
            check_escalations(clock[0])
    finally:
        with app.app_context():
            ChangeDeferral.__table__.create(db.engine, checkfirst=True)
