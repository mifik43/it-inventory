"""Persistent KKM registry: all input and credentials are synthetic."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
import json

import pytest
from cryptography.fernet import Fernet
from flask import Flask
from sqlalchemy import select

from models import KKMRegistryObject, db
from templates.kkm import kkm_config as storage


def sample(oid='obj_01'):
    return dict(id=oid, city='Example', name='Cash register', host='fixture.invalid',
                port=50578, user='synthetic-user', password='synthetic-password')


@pytest.fixture
def local_db(monkeypatch, tmp_path):
    app = Flask('kkm-storage')
    app.config.update(TESTING=True, SQLALCHEMY_DATABASE_URI=f'sqlite:///{tmp_path / "synthetic.db"}')
    db.init_app(app)
    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    with app.app_context():
        db.create_all()
        yield app


def test_recover_missing_file_and_never_resurrect_deleted_rows(local_db):
    assert not storage.migrate_legacy_objects()
    assert storage.load_objects() == []
    assert storage.registry_status() == {'state': 'uninitialized', 'count': 0}
    storage.OBJECTS_FILE.write_text('[]')
    assert not storage.migrate_legacy_objects()
    source = [sample(), sample('obj_02')]
    storage.OBJECTS_FILE.write_text(json.dumps(source))
    assert storage.migrate_legacy_objects()
    assert storage.registry_status() == {'state': 'ready', 'count': 2}
    assert storage.load_objects() == source
    with db.engine.connect() as conn:
        encrypted = conn.execute(select(KKMRegistryObject.encrypted_data)).scalars().all()
    assert all(value.startswith('v2:') for value in encrypted)
    assert all('synthetic-password' not in value and 'synthetic-user' not in value for value in encrypted)
    with storage.edit_objects() as objects:
        objects.clear()
    assert storage.registry_status() == {'state': 'ready', 'count': 0}
    assert storage.migrate_legacy_objects()
    assert storage.load_objects() == []
    # The source remains available for a separately verified backup.
    assert json.loads(storage.OBJECTS_FILE.read_text()) == source


def test_invalid_legacy_and_key_fail_closed(local_db, monkeypatch):
    storage.OBJECTS_FILE.write_text(json.dumps([sample(), sample()]))
    with pytest.raises(storage.RegistryError, match='ID'):
        storage.migrate_legacy_objects()
    assert storage.registry_status() == {'state': 'uninitialized', 'count': 0}
    storage.OBJECTS_FILE.write_text(json.dumps([sample()]))
    key = Fernet.generate_key().decode()
    monkeypatch.setenv('PASSWORD_VAULT_KEY', 'unusable')
    with pytest.raises(storage.RegistryError, match='зашифровать'):
        storage.migrate_legacy_objects()
    assert storage.registry_status() == {'state': 'uninitialized', 'count': 0}
    monkeypatch.setenv('PASSWORD_VAULT_KEY', key)
    assert storage.migrate_legacy_objects()
    storage.OBJECTS_FILE.unlink()
    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    # Deployment rehearsal intentionally uses another key. Startup must leave
    # already imported encrypted records untouched and must not decrypt them.
    assert storage.migrate_legacy_objects()
    with pytest.raises(storage.RegistryError, match='расшифровать'):
        storage.load_objects()
    with pytest.raises(storage.RegistryError):
        with storage.edit_objects() as objects:
            objects.clear()
    monkeypatch.setenv('PASSWORD_VAULT_KEY', key)
    assert storage.load_objects() == [sample()]


def test_atomic_edit_rolls_back(local_db):
    with storage.edit_objects() as objects:
        objects.append(sample())
    with pytest.raises(storage.RegistryError):
        with storage.edit_objects() as objects:
            objects.append(sample())
    assert storage.load_objects() == [sample()]
    assert not storage.OBJECTS_FILE.exists()


def test_postgresql_concurrent_registry_mutations(app_and_db, monkeypatch):
    app, _ = app_and_db
    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    source = [sample()]
    storage.OBJECTS_FILE.write_text(json.dumps(source))
    barrier = Barrier(4)

    def write(n):
        with app.app_context():
            barrier.wait(timeout=10)
            with storage.edit_objects() as objects:
                objects.append(sample(f'new_{n}'))

    with ThreadPoolExecutor(max_workers=4) as executor:
        list(executor.map(write, range(4)))
    objects = storage.load_objects()
    assert len(objects) == 5
    assert {obj['id'] for obj in objects} == {'obj_01', *[f'new_{n}' for n in range(4)]}
    assert storage.registry_status() == {'state': 'ready', 'count': 5}
