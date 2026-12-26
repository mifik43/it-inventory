from datetime import datetime, timedelta, timezone
from io import BytesIO

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding

from models import DeadlineEvent, ModuleSettings, ServiceDeadline, db
from templates.dashboard.reminders import dashboard_reminders
from templates.deadlines.routes import deadlines_bp
from templates.inventory.routes import inventory_bp
from templates.deadlines.service import today
from tests.test_sites import app, login


@pytest.fixture
def admin(app):
    app.register_blueprint(deadlines_bp)
    app.register_blueprint(inventory_bp)
    client = login(app)
    assert client.get('/deadlines/').status_code == 200
    return client


def post(client, path='/deadlines/new', **values):
    with client.session_transaction() as state:
        token = state['browser_csrf_token']
    data = dict(csrf_token=token, organization_id=1, title='Example.Test',
                due_on=today().isoformat(), kind='domain', version=1)
    return client.post(path, data={**data, **values})


def test_access_and_links(app, admin):
    assert admin.get('/deadlines/new').status_code == 200
    assert admin.post('/deadlines/new').status_code == 400
    for key in ('organization_id', 'site_id', 'device_id'):
        assert post(admin, **{key: 2}).status_code == 403
    assert post(admin, title='https://invalid.test').status_code == 400
    path = post(admin, site_id=1, device_id=1).location
    assert 'example.test' in admin.get('/sites/1').text
    assert 'example.test' in admin.get('/inventory/d/1').text
    assert 'example.test' in admin.get('/deadlines/?site_id=1&device_id=1').text
    assert 'Router1' in admin.get(path).text
    assert login(app, org=2).get(path).status_code == 404
    reader = login(app, 3)
    assert 'example.test' in reader.get(path).text
    assert post(reader, path, action='archive').status_code == 403
    with app.app_context():
        db.session.add(ModuleSettings(module_key='deadlines', display_name='Сроки', is_enabled=False))
        db.session.commit()
    assert admin.get(path).status_code == 404
    assert 'example.test' not in admin.get('/sites/1').text


def test_renew_history_and_reminders(app, admin):
    path = post(admin).location
    assert post(admin, path, action='complete').status_code == 400
    due = (today() + timedelta(days=30)).isoformat()
    assert post(admin, path, action='complete', due_on=due).status_code == 302
    assert post(admin, path, action='archive').status_code == 409
    access = dict(devices=True, deadlines=True, providers=False, cubes=False, guest_wifi=False, todo=False)
    with app.test_request_context():
        assert dashboard_reminders(access, [1], today())['items'][0]['record_id'] == 1
        assert not dashboard_reminders(access, [2], today())['items']
        assert DeadlineEvent.query.count() == 2
    assert post(admin, path, action='archive', version=2).status_code == 302
    with app.test_request_context():
        assert not dashboard_reminders(access, [1], today())['items']
    assert 'example.test' in admin.get('/deadlines/?view=archive').text
    assert post(admin, path, action='restore', version=3).status_code == 302
    assert admin.get(path + '/edit').status_code == 200
    assert post(admin, path + '/edit', version=4, owner='Иван').status_code == 302
    assert 'Иван' in admin.get('/deadlines/?view=soon&q=Иван').text


@pytest.mark.parametrize('days', [0, 60])
def test_service_completion(app, admin, days):
    assert post(admin, kind='maintenance', interval_days=3651).status_code == 400
    path = post(admin, kind='maintenance', interval_days=days, due_on='2020-01-01').location
    assert post(admin, path, action='complete').status_code == 400
    assert post(admin, path, action='complete', result='Заменён фильтр').status_code == 302
    assert 'Заменён фильтр' in admin.get(path).text
    with app.app_context():
        row = ServiceDeadline.query.one()
        assert row.archived == (days == 0)
        if days:
            assert row.due_on == today() + timedelta(days=days)


@pytest.mark.parametrize('encoding', [Encoding.PEM, Encoding.DER])
def test_public_certificate(app, admin, encoding):
    key = Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, 'Test')])
    now = datetime.now(timezone.utc)
    expiry = (now + timedelta(days=90)).replace(hour=22)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).serial_number(1)
            .public_key(key.public_key()).not_valid_before(now).not_valid_after(expiry)
            .add_extension(x509.SubjectAlternativeName([x509.DNSName('*.example.test')]), False)
            .sign(key, None).public_bytes(encoding))
    for title, data in [('example.test', cert), ('a.b.example.test', cert),
                        ('a.example.test', cert + b'PRIVATE KEY')]:
        assert post(admin, kind='tls', title=title, certificate=(BytesIO(data), 'x.crt')).status_code == 400
    assert post(admin, kind='tls', title='a.example.test', certificate=(BytesIO(cert), 'x.crt')).status_code == 302
    with app.app_context():
        assert ServiceDeadline.query.one().due_on == expiry.date() + timedelta(days=1)


def test_warranty_replacement_require_device_and_keep_warehouse_state(app, admin):
    from models import Device

    assert post(admin, kind='warranty', title='Гарантия').status_code == 400
    assert post(admin, kind='warranty', title='Гарантия', device_id=2).status_code == 403
    warranty = post(admin, kind='warranty', title='Гарантия Router1', device_id=1).location
    assert warranty and 'Гарантия Router1' in admin.get(warranty).text
    assert post(admin, kind='warranty', title='Дубликат', device_id=1).status_code == 409
    assert post(admin, warranty, action='complete', due_on=(today() + timedelta(days=180)).isoformat()).status_code == 302
    replacement = post(admin, kind='replacement', title='Замена Router1', device_id=1, due_on='2030-01-01').location
    assert replacement and post(admin, replacement, action='complete').status_code == 400
    assert post(admin, replacement, action='complete', result='Новый маршрутизатор установлен').status_code == 302
    assert 'Замена выполнена' in admin.get(replacement).text
    with app.app_context():
        device = db.session.get(Device, 1)
        assert device.status == 'active' and device.location == 'Desk'
        row = ServiceDeadline.query.filter_by(kind='replacement').one()
        assert row.archived and row.due_on.isoformat() == '2030-01-01'
    # A new replacement cycle can be registered after the earlier plan was completed.
    replacement2 = post(admin, kind='replacement', title='Следующая замена', device_id=1, due_on='2035-01-01').location
    assert replacement2 and post(admin, replacement, action='restore', version=2).status_code == 409
    assert post(admin, warranty + '/edit', kind='warranty', title='Гарантия', device_id='', version=2).status_code == 400
    assert 'Гарантия Router1' in admin.get('/devices/1/card').text
    reader = login(app, 3)
    assert reader.get('/deadlines/assets').status_code == 200
    assert post(reader, replacement2, action='archive').status_code == 403


def test_asset_planning_scope_filters_and_nearest_service(app, admin):
    from models import Device

    now = today()
    with app.app_context():
        db.session.add_all([Device(id=3, name='MissingPC', type='pc', location='Desk', organization_id=1),
                            Device(id=4, name='RetiredPC', type='pc', location='Shelf', organization_id=1, status='Списано')])
        db.session.commit()
    assert post(admin, kind='warranty', device_id=4, title='Retired warranty').status_code == 400
    assert post(admin, kind='warranty', device_id=1, title='Old warranty', due_on=(now - timedelta(days=1)).isoformat()).status_code == 302
    assert post(admin, kind='maintenance', device_id=1, title='Check cable', due_on=(now + timedelta(days=20)).isoformat()).status_code == 302
    assert post(admin, kind='maintenance', device_id=1, title='Check UPS', due_on=(now + timedelta(days=60)).isoformat()).status_code == 302
    assert post(admin, kind='replacement', device_id=1, title='Replacement plan', due_on=(now + timedelta(days=200)).isoformat()).status_code == 302
    foreign = login(app, org=2)
    foreign.get('/deadlines/')
    assert post(foreign, kind='warranty', device_id=2, organization_id=2, title='Foreign asset warranty').status_code == 302
    body = admin.get('/deadlines/assets?days=30').text
    assert 'Router1' in body and 'MissingPC' in body and 'Router2' not in body and 'RetiredPC' not in body
    assert (now + timedelta(days=20)).strftime('%d.%m.%Y') in body
    assert (now + timedelta(days=60)).strftime('%d.%m.%Y') not in body
    assert 'Router1' in admin.get('/deadlines/assets?view=past&kind=warranty').text
    assert 'MissingPC' not in admin.get('/deadlines/assets?view=past&kind=warranty').text
    assert 'MissingPC' in admin.get('/deadlines/assets?view=missing&kind=warranty').text
    assert 'Router1' not in admin.get('/deadlines/assets?view=missing&kind=warranty').text
    assert 'Router1' not in admin.get('/deadlines/assets?view=soon&kind=replacement&days=90').text
    assert 'Router1' in admin.get('/deadlines/assets?view=soon&kind=replacement&days=365').text
    assert 'Router1' in admin.get('/deadlines/assets?view=soon&kind=maintenance&days=30').text
    assert 'MissingPC' not in admin.get('/deadlines/assets?q=Router1').text
    assert admin.get('/deadlines/assets?days=200').status_code == 400
    assert admin.get('/deadlines/assets?kind=tls').status_code == 400
    assert admin.get('/deadlines/assets?view=bogus').status_code == 400
    assert admin.get('/deadlines/assets').cache_control.no_store
    assert 'Router2' in login(app, org='all').get('/deadlines/assets').text
    reader = login(app, 3)
    assert 'Добавить гарантию' not in reader.get('/deadlines/assets').text
    assert 'Router2' not in reader.get('/deadlines/assets').text
    with app.app_context():
        assert ServiceDeadline.query.filter_by(kind='maintenance', device_id=1).count() == 2
        db.session.get(Device, 1).status = 'Списано'
        db.session.commit()
        access = dict(devices=True, deadlines=True, providers=False, cubes=False, guest_wifi=False, todo=False)
        assert not any(item['kind'] == 'Гарантия' for item in dashboard_reminders(access, [1], now)['items'])
    assert 'Router1' not in admin.get('/deadlines/assets').text


def test_deadline_granular_permissions_hide_data_and_writes(app, admin):
    from models import Permission, Role
    assert post(admin, device_id=1, title='restricted.example.test').status_code == 302
    with app.app_context():
        role = Role.query.filter_by(name='SuperAdmin').one()
        role.permissions.remove(Permission.query.filter_by(name='deadlines_manage').one())
        db.session.commit()
    assert admin.get('/deadlines/').status_code == 200
    assert post(admin).status_code == 403
    with app.app_context():
        role = Role.query.filter_by(name='SuperAdmin').one()
        role.permissions.remove(Permission.query.filter_by(name='deadlines_read').one())
        db.session.commit()
    assert admin.get('/deadlines/').status_code == 403
    assert 'restricted.example.test' not in admin.get('/inventory/d/1').text
