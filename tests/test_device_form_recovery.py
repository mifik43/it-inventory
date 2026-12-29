"""Failed inventory writes preserve only the submitting user's data."""
# ruff: noqa: F811
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from models import Device, db
from templates.roles.permissions import Permissions as P
from tests.test_device_bulk import browser, bulk_app  # noqa: F401


def fields(**overrides):
    return {'name': 'My edited device', 'model': 'Synthetic model', 'type': 'ПК',
            'serial_number': 'FOREIGN-1', 'mac_address': '02:00:5e:10:00:09',
            'ip_address': '192.0.2.9', 'location': 'Synthetic office',
            'status': 'Резерв', 'assigned_to': 'Synthetic operator',
            'specifications': '<script>Keep my configuration</script>', 'organization_id': '1',
            **overrides}


def test_serial_conflict_preserves_add_and_edit_without_sql_or_foreign_details(bulk_app, caplog):
    app, permissions = bulk_app
    client = browser(app)
    with app.app_context():
        db.session.get(Device, 1).serial_number = 'OWN-1'
        db.session.get(Device, 2).serial_number = 'LOCAL-2'
        db.session.get(Device, 3).serial_number = 'FOREIGN-1'
        db.session.get(Device, 3).name = 'Foreign confidential device'
        # The shared fixture inserts explicit IDs. PostgreSQL sequences are
        # independent; advance only this disposable test sequence before add.
        if db.engine.dialect.name == 'postgresql':
            db.session.execute(text("SELECT setval(pg_get_serial_sequence('devices', 'id'), (SELECT MAX(id) FROM devices), true)"))
        db.session.commit()
    for path in ('/add_device', '/edit_device/1'):
        for serial in ('FOREIGN-1', 'LOCAL-2'):
            response = client.post(path, data=fields(serial_number=serial))
            assert response.status_code == 409
            assert 'Не удалось сохранить устройство' in response.text
            assert 'value="My edited device"' in response.text
            assert 'value="Synthetic model"' in response.text
            assert f'value="{serial}"' in response.text
            assert 'value="192.0.2.9"' in response.text
            assert 'value="Резерв" selected' in response.text
            assert 'value="1" selected' in response.text
            assert '&lt;script&gt;Keep my configuration&lt;/script&gt;' in response.text
            assert 'Foreign confidential device' not in response.text and 'Офис Б' not in response.text
            assert '[SQL:' not in response.text and '[parameters:' not in response.text
            with client.session_transaction() as state:
                assert not any('[SQL:' in str(message) or '[parameters:' in str(message)
                               for message in state.get('_flashes', []))
            assert '[SQL:' not in caplog.text and '[parameters:' not in caplog.text
    with app.app_context():
        assert Device.query.count() == 4
        assert db.session.get(Device, 1).serial_number == 'OWN-1'
        assert db.session.get(Device, 1).name == 'Device-1'
        assert db.session.get(Device, 3).name == 'Foreign confidential device'
    assert client.post('/edit_device/3', data=fields()).status_code == 404
    assert client.post('/edit_device/1', data=fields(organization_id='2')).status_code == 400
    assert client.post('/add_device', data=fields(organization_id='2')).status_code == 400
    assert client.post('/edit_device/1', data=fields(serial_number='OWN-1'),
                       headers={'Origin': 'https://other.invalid'}).status_code == 403
    assert client.post('/edit_device/1', data=fields(serial_number='OWN-1')).status_code == 302
    assert client.post('/add_device', data=fields(name='New device after retry', serial_number='NEW-UNIQUE')).status_code == 302
    with app.app_context():
        assert db.session.get(Device, 1).name == 'My edited device'
        assert db.session.get(Device, 1).organization_id == 1
        assert Device.query.filter_by(name='New device after retry', organization_id=1).count() == 1
    permissions.remove(P.devices_manage)
    assert client.post('/add_device', data=fields()).status_code == 403
    assert client.post('/edit_device/1', data=fields()).status_code == 403


def test_unexpected_database_failure_rolls_back_without_raw_details(bulk_app, monkeypatch, caplog):
    app, _ = bulk_app
    client = browser(app)

    def fail_commit():
        raise SQLAlchemyError('private-driver-details [SQL: synthetic]')

    with monkeypatch.context() as patch:
        patch.setattr(db.session, 'commit', fail_commit)
        response = client.post('/edit_device/1', data=fields(serial_number='UNIQUE-RETRY'))
        assert response.status_code == 503
        assert 'Повторите попытку позже' in response.text and 'value="My edited device"' in response.text
        assert 'private-driver-details' not in response.text and 'private-driver-details' not in caplog.text
        with client.session_transaction() as state:
            assert not any('private-driver-details' in str(message) for message in state.get('_flashes', []))
    with app.app_context():
        assert db.session.get(Device, 1).name == 'Device-1'
        assert db.session.get(Device, 1).serial_number is None
