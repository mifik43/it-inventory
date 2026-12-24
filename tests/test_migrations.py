"""Migration bootstrap checks and an isolated PostgreSQL integration test."""

import os
from pathlib import Path

import pytest
from flask import Flask
from sqlalchemy import text

from migrate_database import apply_sql_migrations
from models import Organization, User, db


@pytest.fixture()
def migration_database():
    uri = os.getenv('MIGRATION_TEST_DATABASE_URI')
    if not uri:
        pytest.skip('Задайте MIGRATION_TEST_DATABASE_URI для изолированной PostgreSQL-БД test_db')

    app = Flask('migration-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI=uri)
    from sqlalchemy.engine import make_url
    parsed = make_url(uri)
    if parsed.get_backend_name() != 'postgresql' or parsed.database != 'test_db':
        pytest.fail('Migration smoke test допускает только PostgreSQL-БД с точным именем test_db')

    db.init_app(app)
    with app.app_context():
        db.session.execute(text('DROP SCHEMA public CASCADE'))
        db.session.execute(text('CREATE SCHEMA public'))
        db.session.commit()
        yield app
        db.session.remove()
        db.engine.dispose()


def test_migrations_apply_to_clean_and_populated_database(migration_database):
    app = migration_database
    with app.app_context():
        import templates.chat.chat_models  # noqa: F401 - Register chat metadata as in app.py.
        assert db.session.execute(text("SELECT to_regclass('public.users')")).scalar() is None
        apply_sql_migrations(app)
        # Simulate the original device_equipment table in this disposable database.
        db.session.execute(text('ALTER TABLE device_equipment DROP COLUMN port, DROP COLUMN server_identity'))
        db.session.execute(text('DROP TABLE device_outages, device_monitors, device_profiles'))
        db.session.execute(text('DROP TABLE ip_reservations, ip_subnets'))
        db.session.execute(text('DROP TABLE deadline_events, service_deadlines'))
        db.session.execute(text('DROP TABLE printer_events'))
        db.session.execute(text('DROP TABLE audit_events'))
        db.session.execute(text('ALTER TABLE helpdesk_events DROP COLUMN source'))
        db.session.add_all([
            Organization(id=1, name='Миграционный тест'),
            User(id=1, username='migration-test', password_hash='unused', organization_id=1),
        ])
        db.session.commit()

        apply_sql_migrations(app)
        assert db.session.get(User, 1).username == 'migration-test'
        db.session.execute(text('SELECT port, server_identity FROM device_equipment LIMIT 1'))
        db.session.execute(text('SELECT source FROM helpdesk_events LIMIT 1'))
        columns = set(db.session.execute(text("""
                SELECT column_name FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'users'
            """)).scalars())
        assert {'avatar', 'last_name', 'first_name', 'patronymic'} <= columns

        tables = set(db.session.execute(text("""
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = 'public'
        """)).scalars())
        assert {'chat_attachment', 'chat_community', 'chat_pinned_message'} <= tables
        assert {'inventory_checks', 'inventory_lines'} <= tables
        assert {'device_outages', 'device_monitors', 'device_profiles'} <= tables
        assert {'ip_subnets', 'ip_reservations'} <= tables
        assert {'service_deadlines', 'deadline_events'} <= tables
        assert 'audit_events' in tables
        assert {'warehouse_items', 'warehouse_movements', 'printer_events'} <= tables
        assert {'helpdesk_tickets', 'helpdesk_events', 'helpdesk_attachments', 'helpdesk_notifications'} <= tables


def test_bootstrap_precedes_first_migration_only_for_empty_schema(tmp_path, monkeypatch):
    migrations = tmp_path / 'migrations'
    migrations.mkdir()
    (migrations / '001.sql').write_text('SELECT username FROM users', encoding='utf-8')
    app = Flask('bootstrap-test', root_path=str(tmp_path))
    app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI='sqlite://')
    db.init_app(app)
    apply_sql_migrations(app)
    with app.app_context():
        db.session.add(User(username='existing', password_hash='unused'))
        db.session.commit()

    def unexpected_bootstrap():
        pytest.fail('A populated schema must run migrations before create_all')

    monkeypatch.setattr(db, 'create_all', unexpected_bootstrap)
    apply_sql_migrations(app)
    with app.app_context():
        assert User.query.filter_by(username='existing').count() == 1


def test_concurrent_device_signals_open_one_incident(migration_database):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from models import Device, DeviceMonitor, DeviceOutage, Ticket, TicketEvent
    from templates.availability.routes import availability_bp, digest
    from templates.availability.service import check_timeouts, utcnow

    app = migration_database
    app.register_blueprint(availability_bp)
    apply_sql_migrations(app)
    token = 'a' * 43
    db.session.add(Organization(id=1, name='Office'))
    db.session.flush()
    db.session.add(Device(id=1, name='Printer', type='Office', location='Desk', organization_id=1))
    db.session.flush()
    db.session.add(DeviceMonitor(device_id=1, organization_id=1, token_hash=digest(token),
                                 timeout_minutes=5, deadline=utcnow(), auto_ticket=True))
    db.session.commit()
    barrier = Barrier(4)

    def send(number):
        with app.app_context():
            barrier.wait(timeout=10)
            if number == 0:
                return check_timeouts()
            return app.test_client().post('/monitoring/devices/signal', json={'state': 'down'},
                                          headers={'Authorization': 'Bearer ' + token}).status_code

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(send, range(4)))
    assert results[0] in (0, 1) and results[1:] == [204, 204, 204]
    assert DeviceOutage.query.count() == Ticket.query.count() == TicketEvent.query.count() == 1
