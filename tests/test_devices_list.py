from pathlib import Path

import pytest
from flask import Flask, g
from jinja2 import ChoiceLoader, DictLoader

from models import SITE_LINKS, Device, ModuleSettings, Organization, Site, User, db
from templates.devices.devices import bluprint_devices_routes
from templates.roles.permissions import Permissions as P


@pytest.fixture()
def device_list_app():
    app = Flask('device-list-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='device-test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([
        DictLoader({'base/base.html': '{% block content %}{% endblock %}'}),
        app.jinja_loader,
    ])
    app.register_blueprint(bluprint_devices_routes)
    app.add_url_rule('/export/<data_type>', endpoint='export_data', view_func=lambda data_type: '')
    app.add_url_rule('/import/<data_type>', endpoint='import_data', view_func=lambda data_type: '')
    app.add_url_rule('/sites/<site_id>', endpoint='sites.detail', view_func=lambda site_id: '')
    db.init_app(app)
    permissions = [P.devices_read]

    @app.before_request
    def test_identity():
        g._cached_user = db.session.get(User, 1)
        g._cached_permissions = permissions

    with app.app_context():
        db.create_all()
        db.session.add_all([
            Organization(id=1, name='Моя организация'),
            Organization(id=2, name='Чужая организация'),
            User(id=1, username='reader', password_hash='unused', organization_id=1),
        ])
        db.session.flush()
        for index in range(27):
            db.session.add(Device(
                name=f'Рабочая станция {index:02d}', model='Model-X', type='Компьютер',
                serial_number=f'SN-{index:02d}', ip_address=f'10.0.0.{index + 1}',
                location='Офис', status='В использовании', organization_id=1,
            ))
        db.session.add(Device(
            name='Чужая рабочая станция', model='Model-X', type='Компьютер',
            serial_number='FOREIGN-1', ip_address='10.1.0.1', location='Филиал',
            status='В использовании', organization_id=2,
        ))
        db.session.commit()

    yield app, permissions
    with app.app_context():
        db.session.remove()
        db.drop_all()


def test_search_filters_and_pagination_preserve_scope(device_list_app):
    app, _ = device_list_app
    client = app.test_client()

    response = client.get('/devices?q=SN-&status=В+использовании&type=Компьютер')
    assert response.status_code == 200
    assert 'Рабочая станция 00' in response.text
    assert 'Чужая рабочая станция' not in response.text
    assert 'Найдено устройств: 27' in response.text
    assert 'type=%D0%9A%D0%BE%D0%BC%D0%BF%D1%8C%D1%8E%D1%82%D0%B5%D1%80' in response.text

    page_two = client.get('/devices?page=2&q=SN-&status=В+использовании&type=Компьютер')
    assert page_two.status_code == 200
    assert 'Рабочая станция 26' in page_two.text
    assert 'Рабочая станция 00' not in page_two.text
    assert 'Чужая рабочая станция' not in page_two.text


def test_search_handles_empty_results_and_clamps_long_query(device_list_app):
    app, _ = device_list_app
    response = app.test_client().get('/devices?q=нет-такого')
    assert response.status_code == 200
    assert 'Устройств по выбранным условиям не найдено' in response.text
    assert 'Найдено устройств: 0</p>' in response.text

    response = app.test_client().get('/devices?q=' + ('x' * 150))
    assert response.status_code == 200
    assert 'x' * 100 in response.text
    assert 'x' * 101 not in response.text


def test_reader_does_not_get_management_controls(device_list_app):
    app, _ = device_list_app
    response = app.test_client().get('/devices')
    assert response.status_code == 200
    assert 'Добавить устройство' not in response.text
    assert 'Редактировать' not in response.text
    assert 'Удалить' not in response.text


def test_device_forms_allow_missing_serial_and_have_distinct_device_types(device_list_app):
    app, permissions = device_list_app
    permissions.append(P.devices_manage)
    client = app.test_client()

    form = client.get('/add_device')
    assert form.status_code == 200
    assert 'name="serial_number" placeholder="Если есть">' in form.text
    assert '<option value="Мини ПК">Мини ПК</option>' in form.text
    assert '<option value="Одноплатный компьютер">Одноплатный компьютер</option>' in form.text

    response = client.post('/add_device', data={
        'name': 'Малый компьютер', 'model': '', 'type': 'Мини ПК',
        'serial_number': '', 'location': 'Серверная', 'status': 'На складе',
        'organization_id': '1',
    })
    assert response.status_code == 302
    with app.app_context():
        device = Device.query.filter_by(name='Малый компьютер').one()
        assert device.serial_number is None
        assert device.type == 'Мини ПК'


@pytest.mark.parametrize('term', ['AA:11:22:33:44:55', 'AA-11-22-33-44-55', 'aa11.2233.4455', 'aa1122334455'])
def test_device_search_matches_mac_formats(device_list_app, term):
    app, _ = device_list_app
    with app.app_context():
        Device.query.filter_by(serial_number='SN-01').one().mac_address = 'aa:11:22:33:44:55'
        db.session.commit()
    html = app.test_client().get('/devices', query_string={'q': term}).text
    assert 'Найдено устройств: 1</p>' in html
    assert 'SN-01' in html and 'aa:11:22:33:44:55' in html


def test_search_devices_by_visible_site_location(device_list_app):
    app, permissions = device_list_app
    with app.app_context():
        db.session.add_all([
            Site(id=10, name='Площадка Северная', organization_id=1, city='Чита', address='Ул. Синтетическая 12'),
            Site(id=11, name='Площадка Северная вторая', organization_id=1, city='Чита'),
            Site(id=12, name='Архив Северная', organization_id=1, archived=True),
            Site(id=20, name='Чужая секретная площадка', organization_id=2, city='Чита'),
        ])
        db.session.flush()
        table = SITE_LINKS['devices']
        first = Device.query.filter_by(serial_number='SN-00').one()
        second = Device.query.filter_by(serial_number='SN-01').one()
        foreign = Device.query.filter_by(serial_number='FOREIGN-1').one()
        db.session.execute(table.insert(), [
            {'site_id': 10, 'resource_id': first.id},
            {'site_id': 11, 'resource_id': first.id},
            {'site_id': 12, 'resource_id': second.id},
            {'site_id': 20, 'resource_id': foreign.id},
            {'site_id': 20, 'resource_id': second.id},  # stale cross-org link
        ])
        db.session.commit()
    client = app.test_client()
    for term in ('Северная', 'Чита', 'Синтетическая'):
        assert 'Найдено устройств: 0</p>' in client.get('/devices', query_string={'q': term}).text
    permissions.append(P.sites_read)
    for term in ('Северная', 'Чита', 'Синтетическая'):
        response = client.get('/devices', query_string={'q': term, 'type': 'Компьютер'})
        assert response.status_code == 200 and 'Найдено устройств: 1</p>' in response.text
        assert 'SN-00' in response.text and 'SN-01' not in response.text
        assert 'FOREIGN-1' not in response.text and 'Чужая секретная площадка' not in response.text
    for term in ('Архив', 'секретная', '%', '_'):
        assert 'Найдено устройств: 0</p>' in client.get('/devices', query_string={'q': term}).text
    with app.app_context():
        db.session.add(ModuleSettings(module_key='sites', display_name='Площадки', is_enabled=False))
        db.session.commit()
    assert 'Найдено устройств: 0</p>' in client.get('/devices?q=Северная').text
    assert 'Найдено устройств: 1</p>' in client.get('/devices?q=SN-00').text
    assert client.post('/devices').status_code == 405
