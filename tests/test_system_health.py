import json
import time
from unittest.mock import Mock

import pytest
from sqlalchemy.exc import OperationalError

from models import ModuleSettings, Permission, Role, UserRole, db
from templates.kkm import kkm_config
from templates.monitoring import health as health_module
from templates.monitoring.health_state import WorkerHealth
from templates.monitoring.monitoring import bluprint_monitoring_routes
from tests.test_sites import app, login


@pytest.fixture
def health_app(app, tmp_path, monkeypatch):
    app.register_blueprint(bluprint_monitoring_routes)
    app.config.update(BACKUP_STATUS_DIR=tmp_path, BACKUP_MAX_AGE_HOURS='36',
                      MONITOR_WATCHDOG=False, GUACAMOLE_PUBLIC_URL='', GUACAMOLE_JSON_SECRET_KEY='',
                      PUBLIC_ORIGIN='https://inventory.invalid')
    # The registry status is deliberately metadata-only. Neither the old JSON
    # registry nor its contents are needed to report health.
    monkeypatch.setattr(kkm_config, 'registry_status', lambda: {'state': 'uninitialized', 'count': 0}, raising=False)

    def no_equipment_request(*args, **kwargs):
        pytest.fail('A health view must not initiate an equipment poll')

    from templates.kkm import kkm_service
    monkeypatch.setattr(kkm_service, 'check_single_object_sync', no_equipment_request)
    monkeypatch.setattr(kkm_config, 'load_objects', no_equipment_request)
    return app


def services(response):
    assert response.status_code == 200
    return {item['name']: item for item in response.json['services']}


def test_system_health_permissions_and_module_switch(health_app):
    endpoint = '/monitoring/api/health'
    assert health_app.test_client().get(endpoint).status_code == 403
    assert login(health_app, 2).get(endpoint).status_code == 403
    # A delegated role manager with no global scope must not see the status.
    with health_app.app_context():
        permission = Permission.query.filter_by(name='roles_manage').one()
        role = Role(name='Health partial', permissions=[permission])
        db.session.add(role)
        db.session.flush()
        db.session.add(UserRole(user_id=3, role_id=role.id))
        db.session.commit()
    assert login(health_app, 3).get(endpoint).status_code == 403
    admin = login(health_app)
    result = admin.get('/monitoring/health')
    assert result.status_code == 200 and 'Состояние сервисов IT Inventory' in result.text
    report = services(admin.get(endpoint))
    assert report['База данных']['state'] == 'ok'
    assert report['Контроль доступности устройств']['state'] == 'disabled'
    assert report['Фоновый опрос ККМ']['state'] == 'disabled'
    assert report['Реестр ККМ']['state'] == 'unchecked'
    assert report['Guacamole']['state'] == 'disabled'
    assert report['Резервная копия PostgreSQL']['level'] == 'warning'
    assert report['Пробное восстановление PostgreSQL']['state'] == 'unchecked'
    assert report['Восстановление файлов и ключей']['state'] == 'unchecked'
    assert report['Хранилище резервных копий']['state'] == 'unchecked'
    assert report['Том PostgreSQL']['state'] == 'unchecked'
    assert 'Пользовательские вложения' in result.text
    with health_app.app_context():
        db.session.add(ModuleSettings(module_key='monitoring', display_name='Monitoring', is_enabled=False))
        db.session.commit()
    assert admin.get(endpoint).status_code == 404
    assert admin.get('/monitoring/health').status_code == 404


def test_gateway_metadata_only_and_credentials_hidden(health_app, monkeypatch):
    admin = login(health_app)
    endpoint = '/monitoring/api/health'
    key = 'a' * 32
    health_app.config.update(GUACAMOLE_PUBLIC_URL='https://inventory.invalid/guacamole/', GUACAMOLE_JSON_SECRET_KEY=key)
    response = admin.get(endpoint)
    assert response.json['gateway_check'] is True
    assert services(response)['Guacamole']['state'] == 'unchecked'
    assert key not in response.text and 'inventory.invalid' not in response.text
    for url in ('https://external.invalid/guacamole/', 'https://inventory.invalid/custom/'):
        health_app.config['GUACAMOLE_PUBLIC_URL'] = url
        response = admin.get(endpoint)
        assert response.json['gateway_check'] is False
        assert services(response)['Guacamole']['state'] == 'unchecked'
        assert url not in response.text
    health_app.config['GUACAMOLE_PUBLIC_URL'] = 'https://login:password@inventory.invalid/guacamole/'
    response = admin.get(endpoint)
    assert not response.json['gateway_check'] and services(response)['Guacamole']['state'] == 'failed'
    assert not any(secret in response.text for secret in ('login:password', key, 'inventory.invalid'))
    monkeypatch.setattr(kkm_config, 'registry_status', lambda: {'state': 'ready', 'count': 0})
    assert services(admin.get(endpoint))['Реестр ККМ']['state'] == 'empty'
    monkeypatch.setattr(kkm_config, 'registry_status', lambda: {'state': 'ready', 'count': 13})
    assert '13' in services(admin.get(endpoint))['Реестр ККМ']['detail']


def test_error_status_no_exception_details(health_app, monkeypatch):
    admin = login(health_app)
    def failure():
        raise OperationalError('SECRET SQL', {}, Exception('private hostname'))
    monkeypatch.setattr(kkm_config, 'registry_status', failure)
    response = admin.get('/monitoring/api/health')
    assert services(response)['Реестр ККМ']['state'] == 'failed'
    assert 'SECRET SQL' not in response.text and 'private hostname' not in response.text
    with health_app.app_context(), monkeypatch.context() as patch:
        # Fail only the health probe, not the preceding authorization query.
        patch.setattr(db.session, 'execute', lambda *args: failure())
        result = health_module.database_health()
        assert result['state'] == 'failed' and 'SECRET SQL' not in str(result)


def test_backup_fresh_failure_and_warning_count(health_app, tmp_path):
    admin = login(health_app)
    endpoint = '/monitoring/api/health'
    initial = admin.get(endpoint).json['warning_count']
    data = {'time': int(time.time()), 'stage': 'verified', 'bytes': 5}
    for name in ('success.json', 'attempt.json'):
        (tmp_path / name).write_text(json.dumps(data))
    response = admin.get(endpoint)
    assert services(response)['Резервная копия PostgreSQL']['state'] == 'ok'
    assert response.json['warning_count'] == initial - 1
    for name in ('success.json', 'attempt.json'):
        (tmp_path / name).write_text(json.dumps({**data, 'time': data['time'] - 37 * 3600}))
    assert services(admin.get(endpoint))['Резервная копия PostgreSQL']['state'] == 'stale'
    (tmp_path / 'attempt.json').write_text(json.dumps({**data, 'stage': 'dump', 'bytes': 0}))
    response = admin.get(endpoint)
    assert services(response)['Резервная копия PostgreSQL']['state'] == 'failed'
    assert response.json['warning_count'] == initial


def test_worker_health_states(monkeypatch):
    name = 'Worker'
    worker = WorkerHealth()
    clock = [100.0]
    monkeypatch.setattr('templates.monitoring.health_state.time.monotonic', lambda: clock[0])
    def state(enabled=True):
        return worker.status(name, enabled=enabled, expected_delay=180, max_runtime=300)['state']
    assert state(False) == 'disabled' and state() == 'unchecked'
    thread = Mock()
    thread.is_alive.return_value = True
    worker.register(thread)
    assert state() == 'unchecked'
    worker.begin()
    clock[0] += 301
    assert state() == 'stale'
    worker.finish(False)
    assert state() == 'failed'
    worker.begin()
    worker.finish(True, count=0)
    assert state() == 'empty'
    worker.begin()
    worker.finish(True, count=3)
    assert state() == 'ok'
    clock[0] += 181
    assert state() == 'stale'
    thread.is_alive.return_value = False
    assert state() == 'failed'


def test_health_warning_in_dashboard_only_for_global_admin(health_app):
    from flask import render_template_string
    health_app.add_url_rule('/', endpoint='index', view_func=lambda: render_template_string(
        '{% if system_health %}health-warnings={{ system_health.warning_count }}{% endif %}'))
    assert 'health-warnings=' in login(health_app).get('/').text
    assert 'health-warnings=' not in login(health_app, 2).get('/').text
    with health_app.app_context():
        db.session.add(ModuleSettings(module_key='monitoring', display_name='Monitoring', is_enabled=False))
        db.session.commit()
    assert 'health-warnings=' not in login(health_app).get('/').text


def test_health_postgresql(logged_in_admin):
    response = logged_in_admin.get("/monitoring/api/health")
    assert response.status_code == 200
    assert response.json["services"][0]["state"] == "ok"


def test_database_role_warning_does_not_hide_other_service_statuses(health_app, monkeypatch):
    admin = login(health_app)
    monkeypatch.setattr(health_module, 'database_role_flags', lambda: {
        'rolsuper': True, 'rolcreaterole': False, 'rolcreatedb': True,
        'rolreplication': False, 'rolbypassrls': False,
    })
    report = services(admin.get('/monitoring/api/health'))
    database = report['База данных']
    assert database['state'] == 'ok' and database['level'] == 'warning'
    assert 'SUPERUSER' in database['detail'] and 'CREATEDB' in database['detail']
    assert report['Реестр ККМ']['state'] == 'unchecked'
