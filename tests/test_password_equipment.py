import base64
import hashlib
from pathlib import Path
from io import BytesIO
import json

import pandas as pd
from flask import session
from werkzeug.exceptions import Forbidden, NotFound
from excel_utils import export_any_type_to_exel, import_from_excel
from models import KnowledgeDiagram, VaultReadEvent
from templates.knowledge.articles.articles import bluprint_articles_routes

from cryptography.fernet import Fernet
from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
from flask import Flask
from templates.auth.session_security import credential_stamp
import pytest
from jinja2 import ChoiceLoader, DictLoader

from migrate_password_vault import migrate
from models import db, Device, DeviceEquipment, Organization, PasswordEntry, PasswordFolder, PasswordHistory, User, UserRole
from templates.devices.devices import bluprint_devices_routes
from templates.password_manager.routes import password_bp
from templates.password_manager.crypto import encrypt_password, decrypt_password, vault_cipher
from templates.roles.database_roles import save_role
from templates.roles.permissions import Permissions, Role


@pytest.fixture()
def vault(monkeypatch):
    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    app = Flask('vault-test', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(TESTING=True, SECRET_KEY='test', SQLALCHEMY_DATABASE_URI='sqlite://')
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader])
    db.init_app(app)
    app.register_blueprint(bluprint_articles_routes)
    app.register_blueprint(password_bp)
    app.register_blueprint(bluprint_devices_routes)
    with app.app_context():
        db.create_all()
        role = Role(None, 'technician', permissions={Permissions.articles_read, Permissions.devices_manage, Permissions.devices_read, Permissions.password_manager_manage, Permissions.password_manager_read})
        save_role(role, db=db.session)
        for i in (1, 2):
            db.session.add(Organization(id=i, name=f'org{i}'))
            db.session.add(User(id=i, username=f'u{i}', password_hash='unused', organization_id=i))
            db.session.add(UserRole(user_id=i, role_id=role.id))
            db.session.add(Device(id=i, name=f'D{i}', type='server', location='HQ', organization_id=i))
            db.session.add(PasswordFolder(id=i, name=f'folder{i}', organization_id=i))
            db.session.add(PasswordEntry(id=i, folder_id=i, name=f'Camera_{i}', tags='office', username='tech', password_encrypted=encrypt_password('vault-secret'), created_by=i))
        db.session.commit()
    client = app.test_client()
    with app.app_context(), client.session_transaction() as s:
        s['credential_stamp'] = credential_stamp(db.session.get(User, 1))
        s['user_id'] = 1
    return app, client


def test_search_and_reveal(vault):
    _, client = vault
    result = client.get('/passwords/search', query_string={'q': 'camera_ OFFICE'})
    assert 'Camera_1' in result.text and 'Camera_2' not in result.text
    for path in ('/passwords/entry/1', '/passwords/entry/1/edit', '/passwords/history/1'):
        response = client.get(path)
        assert response.status_code == 200 and 'vault-secret' not in response.text
        assert response.cache_control.no_store
    headers = {'X-Vault-Action': 'reveal'}
    assert client.post('/passwords/entry/1/reveal').status_code == 403
    assert client.post('/passwords/entry/2/reveal', headers=headers).status_code == 404
    assert client.post('/passwords/entry/1/reveal', headers=headers).json == {'password': 'vault-secret'}


def test_folder_delete_is_superadmin_only(vault):
    app, client = vault
    # A user with password-manager manage permission is not automatically a superadmin.
    assert client.post('/passwords/folder/1/delete', data={'force': '1'}).status_code == 403
    assert client.post('/passwords/folders/bulk_delete',
                       data={'folder_ids': '1'}).status_code == 403
    response = client.get('/passwords/folders')
    assert 'Удалить папку' not in response.text

    with app.app_context():
        superadmin = Role(None, 'SuperAdmin', permissions={
            Permissions.password_manager_read, Permissions.password_manager_manage,
        })
        save_role(superadmin, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=superadmin.id))
        db.session.commit()

    response = client.get('/passwords/folders')
    assert 'Удалить папку' in response.text
    assert client.post('/passwords/folder/1/delete', data={'force': '1'}).status_code == 302
    with app.app_context():
        assert db.session.get(PasswordFolder, 1) is None


def test_legacy_admin_role_sees_folder_delete_button(vault):
    app, client = vault
    with app.app_context():
        admin = Role(None, 'admin', permissions={
            Permissions.password_manager_read, Permissions.password_manager_manage,
        })
        save_role(admin, db=db.session)
        db.session.add(UserRole(user_id=1, role_id=admin.id))
        db.session.commit()

    response = client.get('/passwords/folders')
    assert 'Удалить папку' in response.text
    assert client.post('/passwords/folder/1/delete',
                       data={'force': '1'}).status_code == 302
    with app.app_context():
        assert db.session.get(PasswordFolder, 1) is None


def test_equipment(vault):
    app, client = vault
    url = '/devices/1/equipment'
    data = dict(kind='MikroTik', name='Office router', address='router.local', entry_id=2)
    assert client.post(url, data=data).status_code == 404
    assert client.get('/devices/2/equipment').status_code == 404
    data['entry_id'] = 1
    assert client.post(url, data=data).status_code == 302
    html = client.get(url).text
    assert 'Office router' in html and 'Camera_1' in html and 'vault-secret' not in html
    with app.app_context():
        item = DeviceEquipment.query.one()
        assert item.device.organization_id == 1 and item.entry_id == 1
    # Device rights alone never disclose a credential, even a previously linked one.
    from models import Permission
    with app.app_context():
        read = Permission.query.filter_by(name=Permissions.password_manager_read.value).one()
        read.roles.clear()
        db.session.commit()
    assert 'Camera_1' not in client.get(url).text
    assert client.post(url, data=data).status_code == 403
    assert client.post('/passwords/entry/1/reveal', headers={'X-Vault-Action': 'reveal'}).status_code == 403
    assert client.post(url + '/1/delete').status_code == 302
    with app.app_context():
        assert not DeviceEquipment.query.count() and db.session.get(PasswordEntry, 1)


def test_vault_key_configuration(monkeypatch):
    monkeypatch.delenv('PASSWORD_VAULT_KEY', raising=False)
    with pytest.raises(ValueError, match='Не задан PASSWORD_VAULT_KEY'):
        vault_cipher()

    monkeypatch.setenv('PASSWORD_VAULT_KEY', 'not-a-fernet-key')
    with pytest.raises(ValueError, match='Некорректный PASSWORD_VAULT_KEY'):
        vault_cipher()

    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    assert vault_cipher()


def test_atomic_migration(vault, monkeypatch):
    app, _ = vault
    monkeypatch.setenv('PASSWORD_MANAGER_KEY', 'old-test-key')
    monkeypatch.setenv('PASSWORD_MANAGER_SALT', 'salt')
    key = hashlib.pbkdf2_hmac('sha256', b'old-test-key', b'salt', 100000)
    iv = b'x' * 16
    enc = Cipher(algorithms.AES(key), modes.CBC(iv)).encryptor()
    legacy = base64.b64encode(iv + enc.update(b'test' + bytes([12])*12) + enc.finalize()).decode()
    with app.app_context():
        entry = db.session.get(PasswordEntry, 1)
        entry.password_encrypted = legacy
        row = PasswordHistory(entry_id=1, changed_by=1, old_password_encrypted='damaged')
        db.session.add(row)
        db.session.commit()
        with pytest.raises(ValueError):
            migrate(True)
        assert entry.password_encrypted == legacy
        row.old_password_encrypted = legacy
        db.session.commit()
        assert migrate() == 2 and entry.password_encrypted == legacy
        assert migrate(True) == 2 and migrate() == 0
        assert decrypt_password(row.old_password_encrypted) == decrypt_password(entry.password_encrypted) == 'test'
        with pytest.raises(ValueError):
            decrypt_password(entry.password_encrypted[:-10])
        monkeypatch.delenv('PASSWORD_VAULT_KEY')
        with pytest.raises(ValueError):
            encrypt_password('never use a default')


def test_excel_scope(vault):
    app, _ = vault
    def workbook(orgs):
        rows = [{'name': f'New{i}', 'type': 'router', 'location': 'HQ', 'organization_id': org} for i, org in enumerate(orgs)]
        buf = BytesIO()
        pd.DataFrame(rows).to_excel(buf, index=False)
        buf.seek(0)
        return buf

    with app.test_request_context('/'):
        session.update(user_id=1, current_org_id='all', credential_stamp=credential_stamp(db.session.get(User, 1)))
        kind = 'devices.devices'
        _, output = export_any_type_to_exel(kind)
        assert pd.read_excel(output)['name'].tolist() == ['D1']
        ok, _ = import_from_excel(workbook([1, 2]), kind)
        assert not ok and Device.query.count() == 2
        ok, _ = import_from_excel(workbook([None]), kind)
        assert not ok
        with pytest.raises(Forbidden):
            export_any_type_to_exel('providers.providers')
        with pytest.raises(Forbidden):
            import_from_excel(workbook([1]), 'providers.providers')
        with pytest.raises(NotFound):
            export_any_type_to_exel('unlisted')
        session['current_org_id'] = 1
        ok, _ = import_from_excel(workbook([None]), kind)
        assert ok and Device.query.filter_by(name='New0').one().organization_id == 1
        session['current_org_id'] = 2
        with pytest.raises(Forbidden):
            export_any_type_to_exel(kind)


def test_vault_audit_and_diagram(vault):
    app, client = vault
    with app.app_context():
        db.session.add(KnowledgeDiagram(id=1, title='map', created_by=1, organization_id=1,
            data=json.dumps({'nodes': [{'id': 'mine', 'password_entry_id': 1}, {'id': 'other', 'password_entry_id': 2}]})))
        db.session.commit()
    headers = {'X-Vault-Action': 'reveal'}
    root = '/diagrams/1/node/'
    assert client.get(root + 'mine/password').status_code == 405
    assert client.post(root + 'other/password', headers=headers).status_code == 404
    reply = client.post(root + 'mine/password', headers=headers)
    assert reply.cache_control.no_store and reply.json['password'] == 'vault-secret'
    assert client.post('/passwords/entry/1/reveal', headers=headers).status_code == 200
    with app.app_context():
        assert [(e.user_id, e.entry_id) for e in VaultReadEvent.query.all()] == [(1, 1), (1, 1)]
        assert set(VaultReadEvent.__table__.columns.keys()) == {'id', 'user_id', 'entry_id', 'issued_at'}
