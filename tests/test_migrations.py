"""Migration bootstrap checks and an isolated PostgreSQL integration test."""

import os
from pathlib import Path

import pytest
from flask import Flask
from sqlalchemy import text

from migrate_database import apply_sql_migrations
from models import Device, DeviceEquipment, Organization, User, db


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
        db.session.execute(text('ALTER TABLE device_equipment DROP COLUMN port, DROP COLUMN server_identity, DROP COLUMN remote_options'))
        db.session.execute(text('DROP TABLE device_outages, device_monitors, device_profiles'))
        db.session.execute(text('DROP TABLE cmdb_dependencies, cmdb_items'))
        db.session.execute(text('DROP TABLE ip_reservations, ip_subnets'))
        db.session.execute(text('DROP TABLE deadline_events, service_deadlines'))
        db.session.execute(text('DROP TABLE printer_events'))
        db.session.execute(text('DROP TABLE audit_events'))
        db.session.execute(text('DROP TABLE news_posts'))
        db.session.execute(text('DROP TABLE marketing_content_assets, marketing_asset_versions, marketing_assets, marketing_observations, marketing_publications, marketing_publishers, marketing_content_events, marketing_content, marketing_campaigns'))
        db.session.execute(text('DROP TABLE remote_access_events, remote_allowed_networks, remote_network_changes'))
        db.session.execute(text('DROP TABLE kkm_registry_objects, kkm_registry_state, kkm_allowed_destinations, kkm_security_events'))
        db.session.execute(text('DROP TABLE chat_folder_room, chat_folder'))
        db.session.execute(text('DROP TABLE chat_room_preference'))
        db.session.execute(text('DROP TABLE chat_push_subscription'))
        db.session.execute(text('DROP TABLE todo_comments'))
        db.session.execute(text('ALTER TABLE todos DROP COLUMN start_date, DROP COLUMN created_by_id'))
        db.session.execute(text('ALTER TABLE helpdesk_events DROP COLUMN source'))
        db.session.execute(text('ALTER TABLE helpdesk_tickets DROP COLUMN resolution_due_at'))
        db.session.add_all([
            Organization(id=1, name='Миграционный тест'),
            User(id=1, username='migration-test', password_hash='unused', organization_id=1),
            Device(id=1, name='Legacy server', type='server', location='Fixture', organization_id=1),
        ])
        db.session.flush()
        db.session.execute(text("INSERT INTO device_equipment (device_id, kind, name, address) "
                                "VALUES (1, 'SSH', 'Legacy SSH', 'legacy.example')"))
        db.session.execute(text(
            "INSERT INTO helpdesk_tickets (organization_id, title, description, priority, status, "
            "created_at, updated_at, response_due_at, resolved_at, spent_minutes) VALUES "
            "(1, 'Legacy ticket', 'Created before SLA', 'high', 'resolved', '2026-01-01', "
            "'2026-01-02', '2026-01-01 01:00:00', '2026-01-02', 3)"
        ))
        db.session.execute(text("INSERT INTO todos (title, organization_id) VALUES ('Legacy task', 1)"))
        db.session.commit()

        apply_sql_migrations(app)
        from models import Ticket, Todo, TodoComment
        old_task = Todo.query.one()
        assert old_task.start_date is None and old_task.created_by_id is None
        from datetime import date
        old_task.start_date = date(2026, 12, 29)
        old_task.created_by_id = 1
        db.session.add(TodoComment(todo_id=old_task.id, author_id=1, body='Migration smoke text'))
        db.session.commit()
        legacy = Ticket.query.one()
        assert legacy.resolution_due_at is None and legacy.resolved_at is not None
        assert '2026-01-02' == legacy.resolved_at.strftime('%Y-%m-%d')
        # Repeated migration must leave both legacy and intentionally assigned deadlines intact.
        deadline = legacy.created_at
        legacy.resolution_due_at = deadline
        db.session.commit()
        apply_sql_migrations(app)
        assert Ticket.query.one().resolution_due_at == deadline
        assert Todo.query.one().start_date == date(2026, 12, 29)
        assert TodoComment.query.one().body == 'Migration smoke text'
        assert db.session.get(User, 1).username == 'migration-test'
        db.session.execute(text('SELECT port, server_identity, remote_options FROM device_equipment LIMIT 1'))
        equipment = DeviceEquipment.query.one()
        assert equipment.address == 'legacy.example' and equipment.kind == 'SSH' and equipment.remote_options is None
        db.session.execute(text('SELECT source FROM helpdesk_events LIMIT 1'))
        db.session.execute(text('SELECT push_muted FROM chat_room_preference LIMIT 1'))
        columns = set(db.session.execute(text("""
                SELECT column_name FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'users'
            """)).scalars())
        assert {'avatar', 'last_name', 'first_name', 'patronymic'} <= columns

        tables = set(db.session.execute(text("""
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = 'public'
        """)).scalars())
        assert {'chat_attachment', 'chat_community', 'chat_pinned_message', 'chat_room_preference', 'chat_push_subscription', 'chat_folder', 'chat_folder_room'} <= tables
        assert {'inventory_checks', 'inventory_lines'} <= tables
        assert {'cmdb_items', 'cmdb_dependencies', 'itsm_changes', 'itsm_change_events', 'itsm_change_assets', 'itsm_change_deferrals', 'recurring_task_templates', 'recurring_task_occurrences', 'employee_lifecycles', 'employee_lifecycle_steps', 'employee_lifecycle_events', 'itsm_helpdesk_solutions', 'itsm_helpdesk_solution_reuses'} <= tables
        assert {'device_outages', 'device_monitors', 'device_profiles'} <= tables
        assert {'ip_subnets', 'ip_reservations'} <= tables
        assert {'service_deadlines', 'deadline_events', 'remote_access_events', 'remote_allowed_networks', 'remote_network_changes'} <= tables
        assert {'audit_events', 'news_posts', 'kkm_registry_objects', 'kkm_registry_state', 'kkm_allowed_destinations', 'kkm_security_events'} <= tables
        assert {'marketing_campaigns', 'marketing_content', 'marketing_content_events', 'marketing_publishers', 'marketing_publications',
                'marketing_assets', 'marketing_asset_versions', 'marketing_content_assets', 'marketing_observations'} <= tables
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


def test_chat_preferences_and_read_cursors_on_postgresql(migration_database):
    from templates.auth.session_security import credential_stamp
    from templates.chat.chat_models import (
        ChatMessage,
        ChatRoom,
        ChatRoomMember,
        ChatRoomPreference,
    )
    from templates.chat.chat_routes import bluprint_chat_routes

    app = migration_database
    app.config['SECRET_KEY'] = 'isolated-migration-test'
    app.register_blueprint(bluprint_chat_routes)
    with app.app_context():
        apply_sql_migrations(app)
        db.session.add(Organization(id=1, name='Test'))
        db.session.add_all([User(id=uid, username=f'user-{uid}', password_hash='unused', organization_id=1)
                            for uid in (1, 2)])
        db.session.flush()
        from templates.roles.database_roles import create_roles_tables
        create_roles_tables(db.session)
        db.session.add(ChatRoom(id=1, name='Test chat', organization_id=1, creator_id=1, is_private=True))
        db.session.flush()
        db.session.add_all([ChatRoomMember(room_id=1, user_id=uid) for uid in (1, 2)])
        db.session.add_all([ChatMessage(id=mid, room_id=1, sender_id=2, ciphertext='test', counter=mid)
                            for mid in (1, 2)])
        db.session.commit()
        stamp = credential_stamp(db.session.get(User, 1))
    client = app.test_client()
    client.environ_base['HTTP_X_CHAT_USER'] = '1'
    with client.session_transaction() as browser_session:
        browser_session.update(user_id=1, credential_stamp=stamp)
        from auth_fixture import fixture_login
        fixture_login(client, browser_session)
    assert client.put('/chat/api/rooms/1/preference', json={'state':'pinned'}).json['state'] == 'pinned'
    assert client.put('/chat/api/rooms/1/preference', json={'state':'archived'}).json['state'] == 'archived'
    endpoint = '/chat/api/rooms/1/read-cursor'
    # The migration fixture keeps an outer app context. Close the setup request
    # session before opening independent connections in the concurrent test.
    db.session.remove()
    # Two independent browsers can advance concurrently, but neither can undo the other.
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    cookie = client.get_cookie('session').value
    barrier = Barrier(2)

    def advance(message_id):
        other = app.test_client()
        other.environ_base['HTTP_X_CHAT_USER'] = '1'
        other.set_cookie('session', cookie)
        barrier.wait(timeout=10)
        return other.put(endpoint, json={'message_id':message_id}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(advance, (1, 2))) == [200, 200]
    assert client.get(endpoint).json['message_id'] == 2
    assert client.put(endpoint, json={'message_id':1}).json['message_id'] == 2
    # Reapplying DDL with a prior request transaction still open can wait on
    # our own PostgreSQL locks. Release it before the migration retry.
    db.session.remove()
    apply_sql_migrations(app)
    assert db.session.get(ChatRoomPreference, (1, 1)).state == 'archived'
    # Web Push uses real PostgreSQL upserts without changing archive state.
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

    from templates.chat.push import b64url
    app.config.update(
        CHAT_VAPID_PRIVATE_KEY=b64url(ec.generate_private_key(ec.SECP256R1()).private_numbers().private_value.to_bytes(32, 'big')),
        CHAT_VAPID_SUBJECT='mailto:test@example.invalid',
    )
    point = ec.generate_private_key(ec.SECP256R1()).public_key().public_bytes(Encoding.X962, PublicFormat.UncompressedPoint)
    subscription = {'endpoint':'https://fcm.googleapis.com/fcm/send/isolated-test',
                    'keys':{'p256dh':b64url(point), 'auth':b64url(os.urandom(16))}}
    assert client.post('/chat/api/push', json=subscription).status_code == 200
    assert client.post('/chat/api/push', json=subscription).status_code == 200
    assert client.get('/chat/api/push').json['enabled']
    assert client.put('/chat/api/rooms/1/push-muted', json={'muted':True}).json['muted']
    assert client.get('/chat/api/rooms').json[0]['push_muted']
    assert client.get('/chat/api/rooms').json[0]['preference_state'] == 'archived'
    assert client.delete('/chat/api/push').json == {'enabled':False}
    # Multi-select operations are atomic and idempotent on PostgreSQL.
    db.session.add_all([ChatMessage(id=mid, room_id=1, sender_id=1, counter=mid, ciphertext='test')
                        for mid in (3, 4)])
    db.session.commit()
    favorite = '/chat/api/rooms/1/favorites/bulk'
    delete = '/chat/api/rooms/1/messages/bulk-delete'
    for _ in range(2):
        assert client.post(favorite, json={'message_ids':[3, 4], 'favorite':True}).status_code == 200
    assert set(client.get('/chat/api/favorites').json) == {3, 4}
    assert client.post(delete, json={'message_ids':[1, 3]}).status_code == 403
    assert db.session.get(ChatMessage, 3) is not None
    db.session.remove()
    assert client.post(delete, json={'message_ids':[3, 4]}).json == {'deleted':[3, 4]}
    assert not client.get('/chat/api/favorites').json
    assert db.session.get(ChatMessage, 1) is not None
    folder = client.post('/chat/api/folders', json={'name':'Работа', 'room_ids':[1]})
    assert folder.status_code == 201
    data = folder.json
    assert client.get('/chat/api/folders').json == [data]
    target = '/chat/api/folders/' + str(data['id'])
    assert client.put(target, json={'name':'Проекты', 'room_ids':[1], 'revision':1}).json['revision'] == 2
    assert client.put(target, json={'name':'Stale', 'room_ids':[], 'revision':1}).status_code == 409
    assert client.delete(target+'?revision=2').json['ok']
    assert client.get('/chat/api/folders').json == []
    assert db.session.get(ChatRoom, 1) is not None


def test_finance_migrations_and_concurrent_posting(migration_database):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import date
    from threading import Barrier
    from uuid import uuid4

    from models import (
        InternalExpense,
        ITBudgetRevision,
        ITPurchase,
        ITPurchaseEvent,
        UserRole,
    )
    from templates.auth.session_security import (
        credential_stamp,
        enforce_browser_security,
    )
    from templates.expenses.routes import expenses_bp
    from templates.roles.database_roles import save_role
    from templates.roles.permissions import Permissions as P
    from templates.roles.permissions import Role

    app = migration_database
    app.config['SECRET_KEY'] = 'isolated-finance-test'
    app.register_blueprint(expenses_bp)
    app.before_request(enforce_browser_security)
    apply_sql_migrations(app)
    # Older installs may have no expense ledger; migration creates it before its FK.
    db.session.execute(text('DROP TABLE it_purchase_receipts, it_purchase_events, it_purchases, it_budget_revisions, internal_expenses'))
    db.session.commit()
    apply_sql_migrations(app)
    db.session.add(Organization(id=1, name='Finance test'))
    db.session.flush()
    role = Role(None, 'finance-pg', permissions={P.expenses_manage})
    save_role(role, db=db.session)
    user = User(id=1, username='finance-test', password_hash='unused', organization_id=1)
    db.session.add_all([user, UserRole(user_id=1, role_id=role.id)])
    db.session.add(InternalExpense(organization_id=1, month=date(2026, 10, 1), category='hardware',
                                   amount_kopecks=100, description='Legacy', created_by=1, request_key=str(uuid4())))
    db.session.commit()
    apply_sql_migrations(app)
    assert InternalExpense.query.one().description == 'Legacy'
    token = 'isolated-csrf-token'
    stamp = credential_stamp(db.session.get(User, 1))

    def client():
        c = app.test_client()
        c.environ_base['HTTP_ORIGIN'] = 'http://localhost'
        with c.session_transaction() as state:
            state.update(user_id=1, credential_stamp=stamp, browser_csrf_token=token)
            from auth_fixture import fixture_login
            fixture_login(c, state)
        return c

    c = client()
    assert c.post('/expenses/1/budget', data={'month': '2026-10', 'category': 'hardware', 'amount': '1000.01',
                                             'version': '0', 'reason': 'PG', 'csrf_token': token}).status_code == 303
    form = {'month': '2026-10', 'category': 'hardware', 'amount': '500.01', 'title': 'PG synthetic purchase',
            'supplier': '', 'reason': 'PG', 'key': str(uuid4()), 'csrf_token': token}
    path = c.post('/expenses/1/purchases/add', data=form).location
    assert path
    for version, status in enumerate(('approved', 'ordered', 'received'), 1):
        assert c.post(path + '/transition', data={'version': str(version), 'status': status, 'reason': 'PG',
                                                 'csrf_token': token}).status_code == 303
    db.session.remove()
    barrier = Barrier(2)

    def post():
        with app.app_context():
            c = client()
            barrier.wait(timeout=10)
            result = c.post(path + '/transition', data={'version': '4', 'status': 'posted', 'reason': 'PG',
                            'actual_month': '2026-10', 'actual_amount': '550.11', 'csrf_token': token})
            return result.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: post(), range(2)))
    assert sorted(results) == [303, 409]
    db.session.remove()
    assert InternalExpense.query.count() == 2
    assert ITPurchase.query.one().status == 'posted' and ITPurchaseEvent.query.count() == 5
    assert ITBudgetRevision.query.one().limit_kopecks == 100001
    apply_sql_migrations(app)
    assert InternalExpense.query.count() == 2 and ITPurchaseEvent.query.count() == 5


def test_purchase_receipt_migration_and_concurrent_retry(migration_database):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import date
    from threading import Barrier
    from uuid import uuid4

    from models import ITPurchase, PurchaseReceipt, StockItem, StockMovement, UserRole
    from templates.auth.session_security import (
        credential_stamp,
        enforce_browser_security,
    )
    from templates.expenses.routes import expenses_bp
    from templates.roles.database_roles import save_role
    from templates.roles.permissions import Permissions as P
    from templates.roles.permissions import Role
    from templates.warehouse.routes import warehouse_bp

    app = migration_database
    app.config['SECRET_KEY'] = 'isolated-receipt-test'
    app.register_blueprint(expenses_bp)
    app.register_blueprint(warehouse_bp)
    app.before_request(enforce_browser_security)
    apply_sql_migrations(app)
    db.session.execute(text('DROP TABLE it_purchase_receipts'))
    db.session.add(Organization(id=1, name='Warehouse test'))
    db.session.flush()
    role = Role(None, 'receipts-pg', permissions={P.expenses_view, P.warehouse_read, P.warehouse_manage})
    save_role(role, db=db.session)
    user = User(id=1, username='receipt-test', password_hash='unused', organization_id=1)
    db.session.add_all([user, UserRole(user_id=1, role_id=role.id)])
    purchase = ITPurchase(organization_id=1, month=date(2026, 12, 1), status='ordered', category='hardware',
                          title='Synthetic supply', supplier='', planned_kopecks=100000, request_key=str(uuid4()), created_by=1)
    item = StockItem(organization_id=1, name='Synthetic cable', category='supply', unit='pcs', quantity=5, minimum=1)
    db.session.add_all([purchase, item])
    db.session.commit()
    purchase_id, item_id = purchase.id, item.id
    apply_sql_migrations(app)
    csrf = 'synthetic-receipt-token'
    stamp = credential_stamp(db.session.get(User, 1))
    data = {'csrf_token': csrf, 'key': str(uuid4()), 'item_id': str(item_id), 'quantity': '4', 'note': 'PG synthetic receipt'}
    db.session.remove()
    barrier = Barrier(2)

    def post():
        with app.app_context():
            c = app.test_client()
            c.environ_base['HTTP_ORIGIN'] = 'http://localhost'
            with c.session_transaction() as state:
                state.update(user_id=1, credential_stamp=stamp, current_org_id=1, browser_csrf_token=csrf)
                from auth_fixture import fixture_login
                fixture_login(c, state)
            barrier.wait(timeout=10)
            return c.post(f'/expenses/1/purchases/{purchase_id}/receipt/item', data=data).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda _: post(), range(2))) == [303, 303]
    db.session.remove()
    assert StockItem.query.one().quantity == 9
    assert PurchaseReceipt.query.one().quantity == 4
    assert StockMovement.query.count() == 1 and ITPurchase.query.one().status == 'ordered'
    apply_sql_migrations(app)
    assert PurchaseReceipt.query.count() == 1 and StockItem.query.one().quantity == 9


def test_asset_deadline_indexes_and_planning_on_postgresql(migration_database):
    from datetime import date

    from jinja2 import ChoiceLoader, DictLoader
    from sqlalchemy.exc import IntegrityError

    from models import ServiceDeadline, UserRole
    from templates.auth.session_security import (
        credential_stamp,
        enforce_browser_security,
    )
    from templates.deadlines.routes import deadlines_bp
    from templates.devices.devices import bluprint_devices_routes
    from templates.roles.database_roles import save_role
    from templates.roles.permissions import Permissions as P
    from templates.roles.permissions import Role

    app = migration_database
    app.config['SECRET_KEY'] = 'isolated-asset-planning-test'
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader])
    app.register_blueprint(deadlines_bp)
    app.register_blueprint(bluprint_devices_routes)
    app.before_request(enforce_browser_security)
    apply_sql_migrations(app)
    db.session.execute(text('DROP INDEX uq_active_asset_deadline, ix_service_asset_due'))
    db.session.add(Organization(id=1, name='Synthetic assets'))
    db.session.flush()
    role = Role(None, 'asset-plan-pg', permissions={P.devices_read, P.devices_manage, P.deadlines_read, P.deadlines_manage})
    save_role(role, db=db.session)
    user = User(id=1, username='asset-test', password_hash='unused', organization_id=1)
    device = Device(id=1, name='Synthetic router', type='router', location='Desk', organization_id=1)
    db.session.add_all([user, device, UserRole(user_id=1, role_id=role.id)])
    db.session.commit()
    # Old installations already have maintenance records; new indexes keep them intact.
    for index in range(2):
        db.session.add(ServiceDeadline(organization_id=1, device_id=1, kind='maintenance', title=f'TO {index}',
                                       due_on=date(2030, 1, index+1), interval_days=30))
    db.session.commit()
    apply_sql_migrations(app)
    assert ServiceDeadline.query.count() == 2
    for kind in ('warranty', 'replacement'):
        db.session.add(ServiceDeadline(organization_id=1, device_id=1, kind=kind, title=kind,
                                       due_on=date(2030, 1, 1), interval_days=0))
    db.session.commit()
    db.session.add(ServiceDeadline(organization_id=1, device_id=1, kind='warranty', title='Duplicate',
                                   due_on=date(2031, 1, 1), interval_days=0))
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()
    db.session.add(ServiceDeadline(organization_id=1, device_id=1, kind='warranty', title='Past',
                                   due_on=date(2020, 1, 1), interval_days=0, archived=True))
    db.session.commit()
    apply_sql_migrations(app)
    assert ServiceDeadline.query.count() == 5
    client = app.test_client()
    with client.session_transaction() as state:
        state.update(user_id=1, current_org_id=1, credential_stamp=credential_stamp(db.session.get(User, 1)))
        from auth_fixture import fixture_login
        fixture_login(client, state)
    response = client.get('/deadlines/assets')
    assert response.status_code == 200 and 'Synthetic router' in response.text and '01.01.2030' in response.text


def test_concurrent_support_claim_and_message_retry(migration_database):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime, timedelta
    from threading import Barrier
    from uuid import uuid4

    from models import Ticket, TicketEvent, TicketNotification, UserRole
    from templates.auth.session_security import (
        credential_stamp,
        enforce_browser_security,
    )
    from templates.helpdesk.routes import helpdesk_bp
    from templates.roles.database_roles import save_role
    from templates.roles.permissions import Permissions as P
    from templates.roles.permissions import Role

    app = migration_database
    app.config['SECRET_KEY'] = 'isolated-helpdesk-chat-test'
    app.register_blueprint(helpdesk_bp)
    app.before_request(enforce_browser_security)
    apply_sql_migrations(app)
    db.session.execute(text('ALTER TABLE helpdesk_events DROP COLUMN chat_request_key'))
    db.session.add(Organization(id=1, name='Synthetic support'))
    db.session.flush()
    staff = Role(None, 'support-pg-chat', permissions={P.helpdesk_manage})
    submit = Role(None, 'submit-pg-chat', permissions={P.helpdesk_submit})
    save_role(staff, db=db.session)
    save_role(submit, db=db.session)
    for uid in (1, 2, 3):
        db.session.add_all([User(id=uid, username=f'synthetic{uid}', password_hash='unused', organization_id=1),
                            UserRole(user_id=uid, role_id=staff.id if uid != 3 else submit.id)])
    db.session.commit()
    now = datetime.now(UTC).replace(tzinfo=None)
    ticket = Ticket(organization_id=1, requester_id=3, title='Synthetic ticket', description='Synthetic issue',
                    priority='normal', status='new', created_at=now, updated_at=now,
                    response_due_at=now + timedelta(hours=4))
    db.session.add(ticket)
    db.session.flush()
    db.session.execute(text('INSERT INTO helpdesk_events(ticket_id,author_id,created_at,changes,minutes) VALUES (:id,3,:now,\'Created\',0)'),
                       {'id': ticket.id, 'now': now})
    db.session.commit()
    path = f'/helpdesk/chats/{ticket.id}/action'
    db.session.remove()  # Release the read transaction before additive ALTER TABLE migrations.
    apply_sql_migrations(app)
    stamps = {uid: credential_stamp(db.session.get(User, uid)) for uid in (1, 2, 3)}
    csrf = 'synthetic-chat-token'
    db.session.remove()

    def client(uid):
        c = app.test_client()
        c.environ_base['HTTP_ORIGIN'] = 'http://localhost'
        with c.session_transaction() as state:
            state.update(user_id=uid, credential_stamp=stamps[uid], current_org_id=1, browser_csrf_token=csrf)
            from auth_fixture import fixture_login
            fixture_login(c, state)
        return c

    barrier = Barrier(2)

    def claim(uid):
        with app.app_context():
            c = client(uid)
            barrier.wait(timeout=10)
            # JSON avoids rendering unrelated fixture templates on the rejected claim.
            result = c.post(path, data={'csrf_token': csrf, 'action': 'claim'}, headers={'Accept': 'application/json'})
            return uid, result.status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(claim, (1, 2)))
    assert sorted(code for _, code in results) == [200, 409]
    winner = next(uid for uid, code in results if code == 200)
    db.session.remove()
    assert Ticket.query.one().assignee_id == winner and Ticket.query.one().status == 'in_progress'
    assert TicketEvent.query.count() == 2 and TicketNotification.query.filter_by(user_id=3).count() == 1
    db.session.remove()
    payload = {'csrf_token': csrf, 'action': 'send', 'comment': 'Synthetic answer', 'key': str(uuid4())}
    barrier = Barrier(2)

    def retry():
        with app.app_context():
            c = client(winner)
            barrier.wait(timeout=10)
            return c.post(path, data=payload, headers={'Accept': 'application/json'}).status_code

    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda _: retry(), range(2))) == [200, 200]
    db.session.remove()
    assert TicketEvent.query.count() == 3 and TicketEvent.query.filter_by(chat_request_key=payload['key']).count() == 1
    assert Ticket.query.one().first_response_at is not None
    db.session.remove()
    apply_sql_migrations(app)
    assert TicketEvent.query.count() == 3


def test_marketing_migration_and_concurrent_approval(migration_database):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from uuid import uuid4

    from sqlalchemy.exc import IntegrityError

    import templates.chat.chat_models  # noqa: F401
    from models import (
        MarketingCampaign,
        MarketingContent,
        MarketingContentEvent,
        Permission,
        Role,
        UserRole,
    )
    from templates.auth.session_security import (
        credential_stamp,
        enforce_browser_security,
    )
    from templates.marketing.routes import marketing_bp
    from templates.roles.database_roles import create_roles_tables

    app = migration_database
    app.config.update(SECRET_KEY='marketing-concurrency-test', PUBLIC_ORIGIN='http://localhost')
    app.before_request(enforce_browser_security)
    app.register_blueprint(marketing_bp)
    apply_sql_migrations(app)
    create_roles_tables(db.session)
    db.session.add_all([Organization(id=1, name='Org A'), Organization(id=2, name='Org B')])
    db.session.flush()
    role = Role(name='marketing approval', permissions=Permission.query.filter_by(name='social_approve').all())
    db.session.add(role)
    db.session.flush()
    for uid in (1, 2):
        user = User(id=uid, username=f'reviewer{uid}', password_hash='unused', organization_id=1, is_active=True)
        db.session.add(user)
        db.session.add(UserRole(user_id=uid, role_id=role.id))
    from datetime import UTC, datetime
    timestamp = datetime.now(UTC).replace(tzinfo=None)
    campaign = MarketingCampaign(id=1, organization_id=1, name='Test', goal='', request_key=str(uuid4()),
                                  created_at=timestamp, updated_at=timestamp)
    db.session.add(campaign)
    db.session.flush()
    row = MarketingContent(id=1, organization_id=1, campaign_id=1, title='Test', body='Synthetic',
                           channel='vk', format='post', status='review', version=1, request_key=str(uuid4()),
                           created_at=timestamp, updated_at=timestamp)
    db.session.add(row)
    db.session.commit()
    # Database constraints protect even non-HTTP writes.
    db.session.add(MarketingContent(id=2, organization_id=2, campaign_id=1, title='Cross scope',
        channel='vk', format='post', request_key=str(uuid4()), created_at=timestamp, updated_at=timestamp))
    with pytest.raises(IntegrityError) as cross_scope:
        db.session.commit()
    assert cross_scope.value.orig.diag.constraint_name == 'fk_marketing_content_campaign_org'
    db.session.rollback()
    clients = []
    for uid in (1, 2):
        client = app.test_client()
        client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
        with client.session_transaction() as state:
            state.update(user_id=uid, current_org_id=1, credential_stamp=credential_stamp(db.session.get(User, uid)),
                         browser_csrf_token='test-csrf')
            from auth_fixture import fixture_login
            fixture_login(client, state)
        clients.append(client)
    db.session.remove()
    barrier = Barrier(2)

    def approve(client):
        barrier.wait()
        return client.post('/social/marketing/1/action', data={'csrf_token': 'test-csrf', 'version': 1,
                           'action': 'approve'}).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(approve, clients)) == [302, 409]
    assert db.session.get(MarketingContent, 1).status == 'approved'
    assert db.session.get(MarketingContent, 1).version == 2
    assert MarketingContentEvent.query.filter_by(content_id=1, action='approve').count() == 1


def test_publication_worker_atomic_claim(migration_database, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime
    from threading import Barrier, Lock
    from uuid import uuid4

    from cryptography.fernet import Fernet
    from sqlalchemy.exc import IntegrityError

    import templates.chat.chat_models  # noqa: F401
    from models import (
        MarketingContent,
        MarketingPublication,
        MarketingPublisher,
        Permission,
        Role,
        UserRole,
    )
    from templates.marketing.publication_service import run_one
    from templates.marketing.publish_adapters import Delivery, encrypt_token
    from templates.roles.database_roles import create_roles_tables

    app = migration_database
    monkeypatch.setenv('MARKETING_PUBLISH_KEY', Fernet.generate_key().decode())
    monkeypatch.setenv('MARKETING_PUBLISH_ENABLED', '1')
    now = datetime.now(UTC).replace(tzinfo=None)
    apply_sql_migrations(app)
    create_roles_tables(db.session)
    db.session.add_all([Organization(id=1, name='Org A'), Organization(id=2, name='Org B')])
    db.session.flush()
    role = Role(name='publisher', permissions=Permission.query.filter_by(name='social_publish').all())
    user = User(id=1, username='publisher', password_hash='unused', organization_id=1, is_active=True)
    db.session.add_all([role, user])
    db.session.flush()
    db.session.add(UserRole(user_id=user.id, role_id=role.id))
    target, encrypted = encrypt_token('max', '-123', 'synthetic-only')
    account = MarketingPublisher(id=1, organization_id=1, name='Test channel', channel='max', target=target,
                                  encrypted_token=encrypted, created_at=now, updated_at=now)
    row = MarketingContent(id=1, organization_id=1, title='Post', body='Synthetic copy', channel='max',
                           format='post', status='planned', planned_at=now, version=2, request_key=str(uuid4()),
                           created_at=now, updated_at=now)
    db.session.add_all([account, row])
    db.session.flush()
    values = {'content_id':1,'publisher_id':1,'organization_id':1,'content_version':2,'publisher_version':1,
              'body':'Synthetic copy','channel':'max','target':target,'publisher_name':'Test channel',
              'requested_by':1,'requested_name':'publisher','requested_at':now,'scheduled_at':now}
    db.session.add(MarketingPublication(id=1, request_key=str(uuid4()), **values))
    db.session.commit()
    db.session.add(MarketingPublication(id=2, request_key=str(uuid4()), **{**values, 'organization_id':2, 'status':'failed'}))
    with pytest.raises(IntegrityError) as cross_scope:
        db.session.commit()
    assert cross_scope.value.orig.diag.constraint_name in ('fk_marketing_publication_content_org', 'fk_marketing_publication_publisher_org')
    db.session.rollback()
    db.session.add(MarketingPublication(id=3, request_key=str(uuid4()), **values))
    with pytest.raises(IntegrityError) as duplicate:
        db.session.commit()
    assert duplicate.value.orig.diag.constraint_name == 'uq_marketing_publication_active'
    db.session.rollback()
    db.session.remove()
    barrier = Barrier(2)
    lock = Lock()
    calls = []

    def synthetic_send(*args):
        with lock:
            calls.append(args)
        return Delivery('succeeded', provider_id='synthetic-mid')

    def worker(_):
        with app.app_context():
            barrier.wait()
            return run_one(synthetic_send)

    with ThreadPoolExecutor(max_workers=2) as executor:
        list(executor.map(worker, range(2)))
    assert len(calls) == 1
    assert db.session.get(MarketingPublication, 1).status == 'succeeded'
    assert db.session.get(MarketingContent, 1).status == 'published'


def test_marketing_asset_version_concurrency_and_scope(migration_database, tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import UTC, datetime
    from io import BytesIO
    from threading import Barrier
    from uuid import uuid4

    from PIL import Image
    from sqlalchemy.exc import IntegrityError

    import templates.chat.chat_models  # noqa: F401
    from models import (
        MarketingAsset,
        MarketingAssetVersion,
        MarketingContent,
        MarketingContentAsset,
        MarketingObservation,
        Permission,
        Role,
        UserRole,
    )
    from templates.auth.session_security import (
        credential_stamp,
        enforce_browser_security,
    )
    from templates.marketing.media_routes import media_bp
    from templates.roles.database_roles import create_roles_tables

    app = migration_database
    app.instance_path = str(tmp_path)
    app.config.update(SECRET_KEY='test-creative-only', PUBLIC_ORIGIN='http://localhost')
    app.before_request(enforce_browser_security)
    app.register_blueprint(media_bp)
    now = datetime.now(UTC).replace(tzinfo=None)
    apply_sql_migrations(app)
    create_roles_tables(db.session)
    db.session.add_all([Organization(id=1,name='Org A'), Organization(id=2,name='Org B')])
    db.session.flush()
    role = Role(name='creative editor', permissions=Permission.query.filter_by(name='social_manage').all())
    db.session.add(role)
    db.session.flush()
    for uid in (1,2):
        db.session.add(User(id=uid, username=f'editor{uid}', password_hash='unused', organization_id=1, is_active=True))
        db.session.add(UserRole(user_id=uid, role_id=role.id))
    asset = MarketingAsset(id=1, organization_id=1, title='Creative', category='banner', latest_number=1,
                           version=1, created_at=now, updated_at=now)
    other = MarketingContent(id=1, organization_id=2,title='Other org',channel='vk',format='post',
                             request_key=str(uuid4()), created_at=now, updated_at=now)
    db.session.add_all([asset, other])
    db.session.flush()
    first = MarketingAssetVersion(asset_id=1,organization_id=1,number=1,storage_key='a'*32,filename='original.png',
        kind='image',size_bytes=1,sha256='b'*64,request_key=str(uuid4()),uploader_name='synthetic',created_at=now)
    db.session.add(first)
    db.session.commit()
    db.session.add(MarketingContentAsset(content_id=1,asset_id=1,version_id=first.id,organization_id=2,attached_at=now))
    with pytest.raises(IntegrityError) as denied:
        db.session.commit()
    assert denied.value.orig.diag.constraint_name == 'fk_marketing_link_version_org'
    db.session.rollback()
    db.session.add(MarketingObservation(content_id=1,organization_id=1,observed_on=now.date(),views=1,
        request_key=str(uuid4()),recorder_name='synthetic',created_at=now))
    with pytest.raises(IntegrityError) as denied:
        db.session.commit()
    assert denied.value.orig.diag.constraint_name == 'fk_marketing_observation_content_org'
    db.session.rollback()
    clients=[]
    for uid in (1,2):
        client=app.test_client()
        client.environ_base['HTTP_ORIGIN']='http://localhost'
        with client.session_transaction() as state:
            state.update(user_id=uid,current_org_id=1,credential_stamp=credential_stamp(db.session.get(User,uid)),
                         browser_csrf_token='test-csrf')
            from auth_fixture import fixture_login
            fixture_login(client, state)
        clients.append(client)
    db.session.remove()
    barrier=Barrier(2)

    def upload(client):
        raw=BytesIO()
        Image.new('RGB',(16,16),color='blue').save(raw,format='PNG')
        raw.seek(0)
        barrier.wait()
        return client.post('/social/media/1/version',data={'csrf_token':'test-csrf','version':1,
            'request_key':str(uuid4()),'file':(raw,'banner.png')}).status_code

    with ThreadPoolExecutor(max_workers=2) as executor:
        assert sorted(executor.map(upload,clients))==[302,409]
    assert MarketingAssetVersion.query.filter_by(asset_id=1).count()==2
    assert db.session.get(MarketingAsset,1).latest_number==2
    assert len(list((tmp_path/'marketing-assets').iterdir()))==2  # Original PNG and generated preview only.
    # Aggregate cumulative snapshots on PostgreSQL as well as SQLite; a foreign
    # organization's larger values and an older correction cannot affect this report.
    from flask import session as web_session

    from templates.marketing.analytics_routes import aggregate, rates, report
    role=Role.query.filter_by(name='creative editor').one()
    role.permissions.append(Permission.query.filter_by(name='social_analytics').one())
    local=MarketingContent(id=2,organization_id=1,title='Published local',channel='vk',format='post',
                           request_key=str(uuid4()),status='published',published_at=now,created_at=now,updated_at=now)
    other=db.session.get(MarketingContent,1)
    other.status='published'
    other.published_at=now
    db.session.add(local)
    db.session.flush()
    from templates.marketing.routes import today
    for cid,oid,views,clicks in [(2,1,100,10),(2,1,200,30),(1,2,10000,5000)]:
        db.session.add(MarketingObservation(content_id=cid,organization_id=oid,observed_on=today(),views=views,clicks=clicks,
            request_key=str(uuid4()),recorder_name='synthetic',created_at=now))
    db.session.commit()
    with app.test_request_context('/social/analytics/'):
        web_session.update(user_id=1,current_org_id=1,credential_stamp=credential_stamp(db.session.get(User,1)))
        from templates.auth.login_sessions import issue_session
        issue_session(web_session["user_id"], web_session)
        db.session.commit()
        query,_=report()
        result=aggregate(query)
        assert result['posts']==1 and result['views']==200 and result['clicks']==30
        assert rates(result)['ctr']=='15,00'


def test_platform_catalog_upgrade_preserves_legacy_secret_and_checks_modes(migration_database):
    from datetime import UTC, datetime

    from sqlalchemy.exc import IntegrityError

    import templates.chat.chat_models  # noqa: F401 - register required chat metadata
    from models import MarketingPublisher

    app = migration_database
    now = datetime.now(UTC).replace(tzinfo=None)
    apply_sql_migrations(app)
    db.session.add(Organization(id=1, name='Synthetic'))
    db.session.commit()
    # Simulate the immediate previous production schema, not a clean create_all.
    db.session.execute(text('ALTER TABLE marketing_publishers DROP CONSTRAINT ck_marketing_publisher_mode'))
    db.session.execute(text('ALTER TABLE marketing_publishers DROP CONSTRAINT ck_marketing_publisher_channel'))
    db.session.execute(text("ALTER TABLE marketing_publishers ADD CONSTRAINT ck_marketing_publisher_channel CHECK (channel IN ('telegram','max'))"))
    db.session.execute(text('ALTER TABLE marketing_publishers DROP COLUMN mode, DROP COLUMN public_url'))
    db.session.execute(text("""INSERT INTO marketing_publishers
        (organization_id,name,channel,target,encrypted_token,active,version,created_at,updated_at)
        VALUES(1,'Legacy fixture','telegram','-123','synthetic-encrypted-value',TRUE,1,:now,:now)"""), {'now': now})
    db.session.commit()
    db.session.remove()
    apply_sql_migrations(app)
    db.session.remove()
    apply_sql_migrations(app)
    old = MarketingPublisher.query.filter_by(channel='telegram').one()
    assert old.mode == 'auto' and old.encrypted_token == 'synthetic-encrypted-value' and old.public_url == ''
    db.session.add(MarketingPublisher(organization_id=1, name='Manual fixture', channel='instagram',
        target='example', mode='manual', encrypted_token='', public_url='https://example.test/', created_at=now, updated_at=now))
    db.session.commit()
    for channel, mode, secret in [('instagram', 'auto', 'synthetic'), ('vk','manual','synthetic')]:
        db.session.add(MarketingPublisher(organization_id=1, name='Invalid fixture', channel=channel,
            target='invalid', mode=mode, encrypted_token=secret, created_at=now, updated_at=now))
        with pytest.raises(IntegrityError) as rejected:
            db.session.commit()
        assert rejected.value.orig.diag.constraint_name == 'ck_marketing_publisher_mode'
        db.session.rollback()


def test_problem_management_migration_additive_and_idempotent(migration_database):
    from datetime import UTC, datetime

    from sqlalchemy.exc import IntegrityError

    import templates.chat.chat_models  # noqa: F401
    from templates.itsm.problem_models import Problem

    app = migration_database
    apply_sql_migrations(app)
    db.session.execute(text('DROP TABLE itsm_problem_incidents, itsm_problems'))
    db.session.add(Organization(id=101, name='Synthetic problem organization'))
    db.session.commit()
    db.session.remove()
    apply_sql_migrations(app)
    db.session.remove()
    now = datetime.now(UTC).replace(tzinfo=None)
    db.session.add(Problem(organization_id=101, title='Synthetic problem', created_by=1,
                           updated_by=1, created_at=now, updated_at=now))
    db.session.commit()
    db.session.remove()
    apply_sql_migrations(app)
    assert Problem.query.one().title == 'Synthetic problem'
    assert db.session.execute(text("SELECT to_regclass('public.itsm_problem_incidents')")).scalar() is not None
    row = Problem.query.one()
    row.status, row.verified_by, row.verified_at = 'resolved', 2, now
    with pytest.raises(IntegrityError):
        db.session.commit()  # A verified incident count is required even if NULL.
    db.session.rollback()


def test_service_catalog_additive_migration_idempotent(migration_database):
    from datetime import UTC, datetime

    from sqlalchemy.exc import IntegrityError

    import templates.chat.chat_models  # noqa: F401
    from models import Ticket
    from templates.helpdesk.service_models import ServiceCatalogSetting, ServiceRequest

    app = migration_database
    apply_sql_migrations(app)
    db.session.execute(text('DROP TABLE helpdesk_service_requests, helpdesk_service_catalog_settings'))
    now = datetime.now(UTC).replace(tzinfo=None)
    db.session.add(Organization(id=101, name='Synthetic service organization'))
    db.session.add(Ticket(id=101, organization_id=101, title='Existing ticket', description='Synthetic', priority='normal',
                          status='new', created_at=now, updated_at=now, response_due_at=now))
    db.session.commit()
    db.session.remove()
    apply_sql_migrations(app)
    assert db.session.get(Ticket,101).title == 'Existing ticket'
    db.session.add(ServiceCatalogSetting(organization_id=101, code='access', enabled=False, revision=1,
                                         updated_by=1, updated_at=now))
    db.session.add(ServiceRequest(ticket_id=101, code='access', catalog_revision=0, schema_version=1,
                                  title='Synthetic access'))
    db.session.commit()
    db.session.remove()
    apply_sql_migrations(app)
    assert ServiceCatalogSetting.query.one().enabled is False
    assert db.session.get(ServiceRequest,101).catalog_revision == 0
    db.session.add(ServiceCatalogSetting(organization_id=101, code='access', enabled=True, revision=1,
                                         updated_by=1, updated_at=now))
    with pytest.raises(IntegrityError):
        db.session.commit()
    db.session.rollback()
