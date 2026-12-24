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
    access = dict(devices=True, providers=False, cubes=False, guest_wifi=False, todo=False)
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
