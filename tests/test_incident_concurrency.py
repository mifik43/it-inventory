"""Concurrent watchdog/manual incident operations against a disposable PostgreSQL DB."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier

from migrate_database import apply_sql_migrations
from models import (
    Device,
    DeviceMonitor,
    DeviceOutage,
    Organization,
    Ticket,
    TicketEvent,
    db,
)
from templates.availability.routes import availability_bp, digest
from templates.availability.service import SLA_ESCALATIONS, check_escalations, utcnow
from tests.test_migrations import (
    migration_database as migration_database,  # guarded fixture
)


def test_concurrent_incident_escalations(migration_database):
    app = migration_database
    app.register_blueprint(availability_bp)
    apply_sql_migrations(app)
    token = 'a' * 43
    db.session.add(Organization(id=1, name='Synthetic office'))
    db.session.flush()
    db.session.add(Device(id=1, name='Synthetic router', type='router', location='Desk', organization_id=1))
    db.session.flush()
    db.session.add(DeviceMonitor(device_id=1, organization_id=1, token_hash=digest(token),
                                 timeout_minutes=5, auto_ticket=True))
    db.session.commit()
    assert app.test_client().post('/monitoring/devices/signal', json={'state': 'down'},
                                  headers={'Authorization': 'Bearer ' + token}).status_code == 204
    now = utcnow()
    ticket = Ticket.query.one()
    ticket.response_due_at = ticket.resolution_due_at = now - timedelta(minutes=1)
    db.session.commit()
    barrier = Barrier(4)

    def escalate(_):
        with app.app_context():
            barrier.wait(timeout=10)
            return check_escalations(now)

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(escalate, range(4)))
    assert sum(results) == 2
    db.session.expire_all()
    assert DeviceOutage.query.count() == Ticket.query.count() == 1
    assert TicketEvent.query.filter(TicketEvent.changes.in_(SLA_ESCALATIONS.values())).count() == 2
    assert check_escalations(now) == 0


def test_concurrent_manual_link_and_recovery(migration_database):
    from models import Role, User, UserRole
    from templates.helpdesk.routes import helpdesk_bp
    from templates.roles.database_roles import create_roles_tables
    from tests.test_sites import login

    app = migration_database
    app.config['SECRET_KEY'] = 'isolated-incident-concurrency'
    app.register_blueprint(availability_bp)
    app.register_blueprint(helpdesk_bp)
    apply_sql_migrations(app)
    create_roles_tables(db.session)
    token = 'b' * 43
    db.session.add(Organization(id=1, name='Synthetic office'))
    db.session.flush()
    db.session.add(User(id=1, username='Synthetic manager', password_hash='unused', organization_id=1))
    db.session.add(Device(id=1, name='Synthetic router', type='router', location='Desk', organization_id=1))
    db.session.flush()
    db.session.add(UserRole(user_id=1, role_id=Role.query.filter_by(name='SuperAdmin').one().id))
    db.session.add(DeviceMonitor(device_id=1, organization_id=1, token_hash=digest(token),
                                 timeout_minutes=0, auto_ticket=False))
    db.session.commit()

    def signal(state):
        return app.test_client().post('/monitoring/devices/signal', json={'state': state},
                                      headers={'Authorization': 'Bearer ' + token}).status_code

    clients = [login(app), login(app)]
    for client in clients:
        with client.session_transaction() as state:
            state['browser_csrf_token'] = 'synthetic-csrf'
    assert signal('down') == 204
    db.session.expire_all()
    first_id = DeviceOutage.query.one().id
    barrier = Barrier(2)

    def create(index, outage_id):
        barrier.wait(timeout=10)
        response = clients[index].post(f'/monitoring/devices/incidents/{outage_id}/ticket',
                                       data={'csrf_token': 'synthetic-csrf'})
        return response.status_code, response.location

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda index: create(index, first_id), range(2)))
    assert results[0] == results[1] and results[0][0] == 302
    db.session.expire_all()
    assert Ticket.query.count() == TicketEvent.query.count() == 1
    assert signal('up') == signal('down') == 204
    db.session.expire_all()
    second_id = DeviceOutage.query.filter_by(ended_at=None).one().id
    barrier = Barrier(2)

    def recover():
        barrier.wait(timeout=10)
        return signal('up')

    with ThreadPoolExecutor(max_workers=2) as pool:
        create_future = pool.submit(create, 0, second_id)
        recovery_future = pool.submit(recover)
        created, _ = create_future.result(timeout=15)
        assert recovery_future.result(timeout=15) == 204
    db.session.expire_all()
    second = db.session.get(DeviceOutage, second_id)
    assert second.ended_at is not None
    if created == 302:
        assert second.ticket_id is not None and Ticket.query.count() == 2
        assert TicketEvent.query.filter_by(ticket_id=second.ticket_id, changes='Связь восстановлена').count() == 1
    else:
        assert created == 409 and second.ticket_id is None and Ticket.query.count() == 1
