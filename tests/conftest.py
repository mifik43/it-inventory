import os

import pytest

from config import config
from templates.base.database_helper import db, init_db
from templates.roles.database_roles import create_roles_tables


@pytest.fixture(autouse=True)
def test_env(monkeypatch, tmp_path):
    """Keep both background and on-demand KKM queries away from the real registry."""
    monkeypatch.setenv('KKM_POLLER_ENABLED', 'false')
    monkeypatch.setenv('PASSWORD_VAULT_KEY', 'cZsPpJ4lb0Y15W_xzCMx8kCDg_99lGv66UGYb8M9zGQ=')
    from templates.kkm import kkm_config
    monkeypatch.setattr(kkm_config, 'OBJECTS_FILE', tmp_path / 'test-objects.json')
    monkeypatch.setenv("INITIAL_ADMIN_PASSWORD", "test-admin-password")
    monkeypatch.setattr(config, "SECRET_KEY", "test-only")
    monkeypatch.setattr(config, "PUBLIC_ORIGIN", "http://localhost")
    monkeypatch.setattr(config, "MONITOR_WATCHDOG", False)
    monkeypatch.setattr(config, "RECURRING_TASKS_BACKGROUND", False)
    monkeypatch.setenv("POSTGRES_HOST", "localhost")
    monkeypatch.setenv("POSTGRES_PORT", "5432")
    monkeypatch.setenv("POSTGRES_DB", "test_db")
    monkeypatch.setenv("POSTGRES_USER", "postgres")
    monkeypatch.setenv("POSTGRES_PASSWORD", "password")


@pytest.fixture()
def app_and_db():
    expected_database = os.getenv('TEST_DATABASE_NAME', 'test_db')
    if os.getenv('ALLOW_DESTRUCTIVE_TEST_DB') != '1':
        pytest.skip("Разрушительная PostgreSQL-фикстура отключена; для локальной БД задайте ALLOW_DESTRUCTIVE_TEST_DB=1")
    configured_database = config.SQLALCHEMY_DATABASE_URI
    if configured_database is None or configured_database.database != expected_database:
        pytest.fail(f"Отказ от очистки БД: ожидалась отдельная тестовая БД {expected_database!r}")
    if configured_database.host not in {'localhost', '127.0.0.1', '::1'}:
        pytest.fail('Разрушительная фикстура разрешена только для локального PostgreSQL')
    print("Init isolated PostgreSQL test database")
    from app import app
    with app.app_context():
        print("Drop all data before test")
        if db.engine.url.database != expected_database:
            pytest.fail('Отказ от очистки БД с неожиданным именем')
        if db.engine.url.get_backend_name() != 'postgresql':
            pytest.fail('Разрушительная фикстура разрешена только для PostgreSQL')
        db.drop_all()
        print("Create new tables")
        db.create_all()

        print("Init default data")
        init_db(app)
        create_roles_tables(db.session)

        print("Init routes")
        #from templates.auth.users import bluprint_user_routes
        #import templates.roles.roles_page as roles_page

        #app.register_blueprint(bluprint_user_routes)
        #app.register_blueprint(roles_page.bluprint_roles_routes)

        print("Call test")

        yield app, db.session

        print("Test finished. Clear data")
        db.close_all_sessions()
        #db.session.remove()
        db.engine.dispose()

        db.session.remove()

@pytest.fixture()
def client(app_and_db):
    app, _session = app_and_db
    client = app.test_client()
    client.environ_base['HTTP_ORIGIN'] = 'http://localhost'
    yield client

@pytest.fixture()
def logged_in_admin(client):
    """Тест успешного POST /login"""
    response = client.post('/users/login', data={
        'username': 'admin',
        'password': 'test-admin-password'
    })
    assert response.status_code == 302
    # Проверяем, что сессия установлена
    with client.session_transaction() as sess:
        print(dict(sess))
        assert sess.get('user_id') is not None
        assert 'user_id' in sess
        assert response.headers['Location'] == '/'
    
    yield client
