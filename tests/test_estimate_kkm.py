import json
from types import SimpleNamespace
from pathlib import Path

import pytest
from flask import Flask, g
from jinja2 import ChoiceLoader, DictLoader

from models import ChecklistEstimate, ChecklistTask, db
from templates.checklist.checklist import bluprint_checklist_routes
from templates.checklist.estimate import import_estimate
from templates.kkm import kkm_config, kkm_logger, kkm_routes, kkm_service, uptime
from templates.roles.permissions import Permissions as P


@pytest.fixture
def app(monkeypatch, tmp_path):
    app = Flask('estimate-kkm', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader,
    ])
    app.add_url_rule('/', endpoint='index', view_func=lambda: '')
    app.register_blueprint(bluprint_checklist_routes)
    app.register_blueprint(kkm_routes.bluprint_kkm)
    app.config['PERMS'] = {P.organizations_manage_all, P.kkm_manage, P.checklist_manage, P.expenses_view}

    @app.before_request
    def user():
        g._cached_user = SimpleNamespace(organization_id=None, is_active=True)
        g._cached_permissions = app.config['PERMS']

    from cryptography.fernet import Fernet
    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    monkeypatch.setattr(kkm_config, 'OBJECTS_FILE', tmp_path / 'objects.json')
    monkeypatch.setattr(kkm_service, 'DEVICES_CACHE_FILE', tmp_path / 'cache.json')
    monkeypatch.setattr(kkm_service, 'LOG_DIR', str(tmp_path / 'repair'))
    monkeypatch.setattr(kkm_routes, 'log_action', lambda *args: None)
    for module in (kkm_service, kkm_routes):
        monkeypatch.setattr(module, 'STATUS_CACHE', {})
        monkeypatch.setattr(module, 'DEVICES_TOPOLOGY_CACHE', {})
    monkeypatch.setattr(uptime, 'UPTIME_DIR', tmp_path)
    monkeypatch.setattr(uptime, '_cache', {})
    db.init_app(app)
    with app.app_context():
        db.create_all()
    yield app
    with app.app_context():
        db.session.remove()
        db.drop_all()


def test_estimate_adds_one_stage_preserving_existing_tasks(app):
    source = '''\
,Ярославль Вернисаж/ Реконструкция 2026
,,,,,План,,,Факт
,№ 1,Наименование работ,Ед.изм.,Кол-во,Цена,Стоимость,Примечание,Контрагент,№ УПД,Сумма
,6,Оборудование,,,, 130 000
,6.1,Забор :,компл,65, 2 000, 130 000
,,в т.ч. фанера,шт,67, 742, 49 720,Заказ,Поставщик,КС001215027,49720
,6.2,"Переезд
в Ярославль",шт,1
,6.3,,,,,-
,13,ИТ оборудование и слаботочка
,,Материалы
,13.10,Роутер,,,25077,-
,13.9,Колонки,шт,1,100,100,НЕ устанавливаем
,,,ИТОГО ВСЯ СМЕТА:,,, 8 637 889
'''
    with app.app_context():
        db.session.add(ChecklistTask(stage='Монтаж', task_number='6.1', task_description='Прежняя задача'))
        db.session.commit()
        stage, count = import_estimate(source)
        assert stage == 'Ярославль Вернисаж' and count == 5
        assert db.session.get(ChecklistEstimate, stage).source == source
        with pytest.raises(ValueError, match='уже существует'):
            import_estimate(source)
        assert ChecklistTask.query.count() == 6
        task = ChecklistTask.query.filter_by(task_number='6.1.1').one()
        assert '67 шт' in task.comment and task.status == 'Не начато'
        tid = task.id
    client = app.test_client()
    response = client.get('/checklist', query_string={'stage': stage})
    assert response.status_code == 200
    html = response.text
    assert '8 637 889' in html and 'КС001215027' in html and 'Прежняя задача' not in html
    assert 'НЕ устанавливаем' in html and 'Переезд в Ярославль' in html
    assert html.index('<strong>13.9') < html.index('<strong>13.10')
    assert f'value="{stage}" selected' in client.get(f'/checklist/{tid}/edit').text
    assert client.post(f'/checklist/{tid}/update_status', json={'status': 'В работе'}).json['success']
    app.config['PERMS'] = {P.checklist_read}
    html = client.get('/checklist', query_string={'stage': stage}).text
    assert 'КС001215027' not in html and '8 637 889' not in html
    assert 'в т.ч. фанера' not in html  # Unassigned legacy rows are global-admin only.


def test_kkm_pages_and_registry(app):
    client = app.test_client()
    for path in ('', 'cards', 'kkt-firmware', 'auto-repair-log'):
        page = client.get('/kkm/' + path)
        assert page.status_code == 200
        assert "fetch('/api/" not in page.text and 'fetch(`/api/' not in page.text
        assert page.text.count('x-data="dashboard()"') == int(path in ('', 'cards'))
    assert client.get('/kkm/api/objects').headers['X-KKM-Registry-State'] == 'uninitialized'
    data = dict(name='Касса', city='Город', host='test', password='hidden', kkt_sn_manual='SN1')
    url = '/kkm/api/objects'
    response = client.post(url, json=data)
    item = response.json['object']
    assert 'hidden' not in response.text and item['kkt_sn_manual'] == 'SN1'
    assert client.get(url).headers['X-KKM-Registry-State'] == 'ready'
    oid = item['id']
    assert client.put(f'{url}/{oid}', json={'name': 'Касса 2'}).status_code == 200
    exported = client.get(url).json
    assert exported[0]['name'] == 'Касса 2' and 'password' not in exported[0]
    assert client.post(url + '/import', json=exported).status_code == 200
    assert client.post(url + '/import', json=exported * 2).status_code == 400
    with app.app_context():
        assert kkm_config.get_object_by_id(oid)['password'] == 'hidden'
    app.config['PERMS'] = {P.kkm_read}
    assert client.get(url).status_code == 403
    app.config['PERMS'].add(P.organizations_manage_all)
    assert client.get(url).status_code == 200
    assert client.delete(f'{url}/{oid}').status_code == 403
    assert 'rebootKkm(' not in client.get('/kkm/').text
    app.config['PERMS'].add(P.kkm_manage)
    assert client.delete(f'{url}/{oid}').status_code == 200
    response = client.get(url)
    assert response.json == [] and response.headers['X-KKM-Registry-State'] == 'ready'


def test_kkm_availability_and_cached_poll(app, tmp_path, monkeypatch):
    client = app.test_client()
    (tmp_path / '2020-01.csv').write_text(
        'ts,obj_id,obj_name,status,server_uptime,last_error\n'
        '2020-01-01T10:00:00,t,Test,online,,\n'
        '2020-01-01T10:05:00,t,Test,offline,,timeout\n'
        '2020-01-01T10:15:00,t,Test,online,,\n')
    url = '/kkm/api/uptime/'
    assert client.get(url + 'periods').json['default'] == '7d'
    assert client.get(url + 'detail').status_code == 400
    assert client.get(url + 'summary?period=bad').json['objects'] == {}
    data = client.get(url + 'summary?period=all').json['objects']['t']
    assert data['uptime_pct'] == 66.67 and data['downtime_sec'] == 600
    detail = client.get(url + 'detail?obj_id=t&period=all').json
    assert detail['incidents'][0]['duration_sec'] == 600
    assert detail['bars'] == client.get(url + 'bars?period=all').json['bars']['t']
    obj = dict(id='one', city='Город', name='Площадка')
    monkeypatch.setattr(kkm_service, 'connection_url', lambda obj: 'fixture')
    monkeypatch.setattr(kkm_service, 'check_single_object_sync', lambda *a, **k: dict(online=True))
    monkeypatch.setitem(kkm_service.GLOBAL_SETTINGS, 'poll_interval', 300)
    assert not kkm_service.get_cached_or_fetch_status(obj)['cached']
    assert kkm_service.get_cached_or_fetch_status(obj)['cached']
    assert uptime.statistics('24h')[0]['one']['total_points'] == 1


def test_kkm_log_pagination_and_targeted_delete(app, tmp_path, monkeypatch):
    path = tmp_path / 'test.log'
    path.write_text('[2026-01-01 10:00] [INFO] [ACTION] new\n')
    Path(str(path) + '.1').write_text('[2026-01-01 09:00] [INFO] [ACTION] older\n')
    monkeypatch.setattr(kkm_logger, 'SYSTEM_LOG_FILE', str(path))
    monkeypatch.setattr(kkm_logger, 'MEMORY_LOGS', kkm_logger.deque())
    monkeypatch.setattr(kkm_logger, 'ACTIVE_VIEWERS', {})
    client = app.test_client()
    page = client.get('/kkm/api/system/logs?viewer_id=test&limit=1&offset=1').json
    assert page['total'] == 2 and page['logs'][0]['msg'] == 'older'
    repair = tmp_path / 'repair' / 'auto_repair_2026_01.json'
    repair.parent.mkdir()
    repair.write_text(json.dumps([dict(host='test', timestamp=t) for t in ['a', 'b']]))
    assert client.delete('/kkm/api/auto-repair/logs?host=test&timestamp=b').json['success']
    assert json.loads(repair.read_text()) == [dict(host='test', timestamp='a')]
    assert client.delete('/kkm/api/auto-repair/logs').json['success']
    assert not repair.exists() and path.exists()


def test_dashboard_reads_only_recent_kkm_results(logged_in_admin, monkeypatch):
    from time import time
    from templates.dashboard.scope import dashboard_module_access

    assert not dashboard_module_access({P.kkm_read})['kkm']
    assert dashboard_module_access({P.kkm_read, P.organizations_manage_all})['kkm']
    objects = [dict(id=str(n), host='test.invalid', port=5000) for n in range(4)]
    monkeypatch.setattr(kkm_config, 'load_objects', lambda: objects)
    monkeypatch.setattr(kkm_service, 'get_cached_or_fetch_status',
                        lambda *a, **k: pytest.fail('Дашборд не должен опрашивать ККМ'))
    current = dict(host='test.invalid', port=5000, online=True, devices=[])
    cache = {'1': dict(timestamp=time() - 700, data=current),
             '2': dict(timestamp=time(), data={**current, 'host': 'old.invalid'})}
    monkeypatch.setattr(kkm_service, 'STATUS_CACHE', cache)
    page = logged_in_admin.get('/')
    assert 'за последние 10 минут для 4 из 4' in page.text and 'Все онлайн' not in page.text
    cache['3'] = dict(timestamp=time(), data=current)
    page = logged_in_admin.get('/')
    assert 'за последние 10 минут для 3 из 4' in page.text and 'Все онлайн' not in page.text
    assert 'href="#kkm-problems"' not in page.text
    cache['3']['data'] = {**current, 'online': False}
    page = logged_in_admin.get('/')
    assert 'href="#kkm-problems"' in page.text and 'id="kkm-problems"' in page.text


def test_kkm_restore_empty_registry_44_legacy_objects_without_overwriting(app):
    client = app.test_client()
    url = '/kkm/api/objects'
    for page in ('/kkm/', '/kkm/cards'):
        html = client.get(page).text
        assert html.count('aria-label="Восстановить из JSON"') == 1
        assert 'Пока нет объектов ККМ' in html
        assert 'Реестр ККМ ещё не перенесён' not in html
    assert client.get(url).json == []
    legacy = [
        {'id': f'obj_{i:02}', 'city': f'Example {i}', 'name': 'Synthetic',
         'address': 'Test street', 'legal_entity': 'Test company',
         'host': f'192.168.10.{i}', 'port': 50578, 'user': 'Admin',
         'password': 'synthetic-password', 'atol_subscription': '', 'kkt_sn_manual': ''}
        for i in range(1, 45)
    ]
    assert client.post(url + '/import?restore=1', json=legacy + legacy[:1]).status_code == 400
    assert client.get(url).json == []
    restored = client.post(url + '/import?restore=1', json=legacy)
    assert restored.status_code == 200 and restored.json['count'] == 44
    response = client.get(url)
    assert response.headers['X-KKM-Registry-State'] == 'ready'
    assert len(response.json) == 44
    assert all('password' not in obj and obj['connection_error'] for obj in response.json)
    assert 'synthetic-password' not in response.text
    # If a second administrator or restored file populates the registry,
    # a stale empty-state button cannot overwrite it.
    assert client.post(url + '/import?restore=1', json=legacy[:1]).status_code == 409
    assert len(client.get(url).json) == 44
    with app.app_context():
        assert kkm_config.get_object_by_id('obj_01')['password'] == 'synthetic-password'
        assert not kkm_config.OBJECTS_FILE.exists()
    app.config['PERMS'] = {P.kkm_read, P.organizations_manage_all}
    assert 'aria-label="Восстановить из JSON"' not in client.get('/kkm/').text
    assert client.post(url + '/import?restore=1', json=legacy).status_code == 403
