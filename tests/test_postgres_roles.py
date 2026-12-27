"""True PostgreSQL role and table-ownership migration tests, no production data."""

import os
import secrets
import subprocess
import sys
import tempfile
from pathlib import Path

import psycopg2
import pytest
from flask import Flask
from psycopg2 import sql
from sqlalchemy.engine import make_url

from migrate_database import apply_sql_migrations
from models import User, db
from scripts.provision_postgres_roles import (
    ProvisionError,
    Settings,
    expected_tables,
    provision,
)


def test_expected_tables_cover_models_and_migrations():
    import templates.chat.chat_models
    import templates.chat.pairing  # noqa: F401
    assert set(db.metadata.tables) <= expected_tables()


@pytest.fixture
def isolated_settings():
    uri = os.getenv("MIGRATION_TEST_DATABASE_URI")
    if not uri:
        pytest.skip("Dedicated PostgreSQL integration test requires isolated test_db.")
    url = make_url(uri)
    if (url.get_backend_name() != "postgresql" or url.database != "test_db" or
            url.host not in {"127.0.0.1", "localhost", "::1"} or os.getenv("ALLOW_DESTRUCTIVE_TEST_DB") != "1"):
        pytest.fail("Role integration requires the explicitly authorized loopback test_db cluster.")
    token = secrets.token_hex(5)
    settings = Settings(url.host, url.port or 5432, "it_inventory_role_" + token,
                        url.username, url.password, "inventory_app_" + token, secrets.token_hex(20),
                        "inventory_backup_" + token, secrets.token_hex(20))
    admin = psycopg2.connect(host=url.host, port=url.port or 5432, dbname="test_db",
                             user=url.username, password=url.password)
    admin.autocommit = True
    with admin.cursor() as cur:
        cur.execute("SELECT rolsuper FROM pg_roles WHERE rolname=current_user")
        if not cur.fetchone()[0]:
            admin.close()
            pytest.fail("The isolated PostgreSQL integration fixture needs its own bootstrap superuser.")
        cur.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(settings.database)))
    try:
        yield settings
    finally:
        with admin.cursor() as cur:
            cur.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(settings.database)))
            for name in (settings.app_user, settings.backup_user):
                cur.execute(sql.SQL("DROP ROLE IF EXISTS {}").format(sql.Identifier(name)))
        admin.close()


def query(settings, user, password, statement, params=None):
    conn = settings.connect(user, password)
    try:
        with conn, conn.cursor() as cur:
            cur.execute(statement, params)
            return cur.fetchall() if cur.description else None
    finally:
        conn.close()


def app_query(settings, statement, params=None):
    return query(settings, settings.app_user, settings.app_password, statement, params)


def admin_query(settings, statement, params=None):
    return query(settings, settings.admin_user, settings.admin_password, statement, params)


def backup_query(settings, statement, params=None):
    return query(settings, settings.backup_user, settings.backup_password, statement, params)


def run_migrations(settings, as_app):
    from sqlalchemy.engine import URL

    import templates.chat.chat_models
    import templates.chat.pairing  # noqa: F401
    user, password = ((settings.app_user, settings.app_password) if as_app else
                      (settings.admin_user, settings.admin_password))
    app = Flask("role-fixture", root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI=URL.create("postgresql+psycopg2", username=user,
                      password=password, host=settings.host, port=settings.port, database=settings.database))
    db.init_app(app)
    with app.app_context():
        apply_sql_migrations(app)
        db.create_all()
        if not User.query.filter_by(username="role-fixture").first():
            db.session.add(User(username="role-fixture", password_hash="synthetic"))
            db.session.commit()
        assert User.query.filter_by(username="role-fixture").count() == 1
        db.session.remove()
        db.engine.dispose()


def check_app_entrypoint(s):
    # Exercise the actual Flask startup, including SQL/secret migrations and the public login route.
    with tempfile.TemporaryDirectory(prefix="inventory-role-app-test-") as d:
        env = {**os.environ, "HOME": d, "PUBLIC_ORIGIN": "http://localhost", "POSTGRES_HOST": s.host, "POSTGRES_PORT": str(s.port),
               "POSTGRES_DB": s.database, "POSTGRES_USER": s.app_user, "POSTGRES_PASSWORD": s.app_password,
               "SECRET_KEY": "synthetic-role-test", "PASSWORD_VAULT_KEY": "AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
               "CHAT_KEY_ENCRYPTION_KEY": "AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE=",
               "INITIAL_ADMIN_PASSWORD": "role-fixture-admin-only", "MONITOR_WATCHDOG": "false",
               "KKM_POLLER_ENABLED": "false", "MARKETING_PUBLISH_ENABLED": "0",
               "KKM_DATA_DIR": d, "KKM_LOG_DIR": d, "LOG_DIR": d}
        result = subprocess.run([sys.executable, "-c", "from app import app; c=app.test_client(); assert c.get('/healthz').status_code==200; assert c.get('/users/login').status_code==200"],
                                check=False, cwd=Path(__file__).resolve().parents[1], env=env, capture_output=True, timeout=60)
        # Do not publish worker output, even in a failure (contains database/log context).
        assert result.returncode == 0, "Restricted application startup or HTTP smoke test failed."


def assert_restricted_roles(s):
    for user, password in [(s.app_user,s.app_password),(s.backup_user,s.backup_password)]:
        assert query(s,user,password,"SELECT rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls FROM pg_roles WHERE rolname=current_user") == [(False, False, False, False, False)]
        assert query(s,user,password,"SELECT has_database_privilege(current_user,current_database(),'CREATE')") == [(False,)]
    assert backup_query(s,"SELECT username FROM users WHERE username='role-fixture'") == [("role-fixture",)]
    assert backup_query(s,"SELECT has_schema_privilege(current_user,'public','CREATE')") == [(False,)]
    for forbidden in ("SET transaction_read_only=off; INSERT INTO users(username,password_hash) VALUES ('unauthorized','fake')",
                      "SET transaction_read_only=off; SELECT nextval('users_id_seq')",
                      "SET transaction_read_only=off; CREATE TABLE forbidden(id int)"):
        with pytest.raises(psycopg2.errors.InsufficientPrivilege):
            backup_query(s,forbidden)
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        app_query(s,"CREATE ROLE forbidden_test")
    with pytest.raises(psycopg2.errors.InsufficientPrivilege):
        app_query(s,"SET ROLE " + s.admin_user)
    # pg_dump needs the data in all app tables plus sequence values, not superuser.
    # CI's exact-image pg_dump is also exercised by docker-smoke; an arbitrary host
    # pg_dump can be older than the server, so only use an explicitly selected client.
    pg_dump = os.getenv("TEST_PG_DUMP")
    if pg_dump:
        # Never pass the password on command line.
        result = subprocess.run([pg_dump, "-h", s.host, "-p", str(s.port), "-U", s.backup_user, "-d", s.database, "-Fc"],
                                check=False, env={**os.environ, "PGPASSWORD": s.backup_password}, capture_output=True, timeout=30)
        assert result.returncode == 0 and result.stdout.startswith(b"PGDMP")


def test_fresh_roles_startup_and_backup(isolated_settings):
    s = isolated_settings
    assert provision(s, "check")["tables"] == 0
    assert admin_query(s,"SELECT rolname FROM pg_roles WHERE rolname IN (%s,%s)",(s.app_user,s.backup_user)) == []
    provision(s,"initialize")
    check_app_entrypoint(s)
    run_migrations(s,as_app=True)
    assert_restricted_roles(s)
    # A subsequent one-shot service is idempotent and does not rotate passwords.
    assert provision(s,"initialize")["transfer"] == 0
    run_migrations(s,as_app=True)
    assert_restricted_roles(s)


def test_transfer_known_tables_only_from_stopped_legacy_app(isolated_settings):
    s = isolated_settings
    run_migrations(s,as_app=False)
    admin_query(s,"CREATE TABLE unrelated_fixture (id serial PRIMARY KEY, label text)")
    admin_query(s,"INSERT INTO unrelated_fixture(label) VALUES ('untouched')")
    plan = provision(s,"check")
    assert plan["tables"] > 100 and plan["transfer"] == plan["tables"] and plan["unrelated"] == 2
    with pytest.raises(ProvisionError,match="Unrelated relations"):
        provision(s,"apply-existing")
    assert admin_query(s,"SELECT label FROM unrelated_fixture") == [("untouched",)]
    assert admin_query(s,"SELECT tableowner FROM pg_tables WHERE tablename='unrelated_fixture'") == [(s.admin_user,)]
    assert admin_query(s,"SELECT rolname FROM pg_roles WHERE rolname IN (%s,%s)",(s.app_user,s.backup_user)) == []
    # Only the test controls this synthetic unrelated table. Production migration never removes it.
    admin_query(s,"DROP TABLE unrelated_fixture")
    admin_query(s,"CREATE SCHEMA other_fixture; CREATE TABLE other_fixture.private_fixture(id int)")
    assert provision(s,"check")["unrelated"] == 1
    with pytest.raises(ProvisionError,match="Unrelated relations"):
        provision(s,"apply-existing")
    assert admin_query(s,"SELECT to_regclass('other_fixture.private_fixture')::text") == [("other_fixture.private_fixture",)]
    # The test owns this disposable schema; production setup never drops another schema.
    admin_query(s,"DROP SCHEMA other_fixture CASCADE")
    with pytest.raises(ProvisionError,match="explicitly rehearsed"):
        provision(s,"initialize")
    conn = s.connect(s.admin_user,s.admin_password)
    try:
        with pytest.raises(ProvisionError,match="sessions"):
            provision(s,"apply-existing")
    finally:
        conn.close()
    provision(s,"apply-existing")
    check_app_entrypoint(s)
    run_migrations(s,as_app=True)
    assert_restricted_roles(s)
    # Existing administrator can read the transferred records for a rollback/backup.
    assert admin_query(s,"SELECT username FROM users WHERE username='role-fixture'") == [("role-fixture",)]


def test_refuses_unmanaged_roles_without_changing_their_privileges(isolated_settings):
    s = isolated_settings
    admin_query(s, sql.SQL("CREATE ROLE {} SUPERUSER LOGIN").format(sql.Identifier(s.app_user)))
    with pytest.raises(ProvisionError,match="already exists"):
        provision(s,"initialize")
    assert admin_query(s,"SELECT rolsuper FROM pg_roles WHERE rolname=%s",(s.app_user,)) == [(True,)]
    assert admin_query(s,"SELECT rolname FROM pg_roles WHERE rolname=%s",(s.backup_user,)) == []
