"""PostgreSQL migration smoke tests; require an explicitly named disposable DB."""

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
        from templates.chat.chat_models import ChatIdentity, ChatRoom, ChatMessage, ChatAttachment
        from models import (NetworkScan, ScanTask, PasswordFolder, NetworkDevice,
                            WhitelistNetwork, TimeTrackingEmployee, DocumentApprovalStep)

        db.create_all()
        # A deployed (populated) schema has legacy feature tables before these
        # additive SQL changes are applied. Create only those pre-existing tables
        # that are intentionally outside the current ORM metadata.
        for model in (ChatIdentity, ChatRoom, ChatMessage, ChatAttachment,
                      NetworkScan, ScanTask, PasswordFolder, NetworkDevice,
                      WhitelistNetwork, TimeTrackingEmployee, DocumentApprovalStep):
            model.__table__.create(db.engine, checkfirst=True)
        apply_sql_migrations(app)
        db.session.add_all([
            Organization(id=1, name='Миграционный тест'),
            User(id=1, username='migration-test', password_hash='unused', organization_id=1),
        ])
        db.session.commit()

        apply_sql_migrations(app)
        assert db.session.get(User, 1).username == 'migration-test'
        columns = set(db.session.execute(text("""
                SELECT column_name FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = 'users'
            """)).scalars())
        assert 'avatar' in columns

        tables = set(db.session.execute(text("""
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = 'public'
        """)).scalars())
        assert {'chat_attachment', 'chat_community', 'chat_pinned_message'} <= tables