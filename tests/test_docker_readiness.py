"""Readiness and configurable persistent KKM paths, isolated fixtures only."""
import os
from pathlib import Path
import subprocess
import sys

from sqlalchemy.exc import OperationalError

from models import db


def test_healthz_ready_and_database_failure(app_and_db, monkeypatch):
    app, _ = app_and_db
    client = app.test_client()
    response = client.get('/healthz')
    assert response.status_code == 200 and response.json == {'status': 'ok'}
    assert response.cache_control.no_store

    def unavailable(*args, **kwargs):
        raise OperationalError('SELECT 1', {}, RuntimeError('synthetic private diagnostic'))
    monkeypatch.setattr(db.session, 'execute', unavailable)
    response = client.get('/healthz')
    assert response.status_code == 503 and response.json == {'status': 'unavailable'}
    assert 'synthetic private diagnostic' not in response.text


def test_kkm_container_paths_are_configurable(tmp_path):
    root = Path(__file__).resolve().parents[1]
    code = """from templates.kkm import kkm_config as c
from pathlib import Path
from flask import Flask
from models import db
from cryptography.fernet import Fernet
import os
assert Path(c.OBJECTS_FILE).parent == Path(os.environ['KKM_DATA_DIR'])
assert Path(c.LOG_DIR) == Path(os.environ['KKM_LOG_DIR'])
os.environ['PASSWORD_VAULT_KEY'] = Fernet.generate_key().decode()
app = Flask('test-kkm-paths')
app.config['SQLALCHEMY_DATABASE_URI'] = 'sqlite://'
db.init_app(app)
with app.app_context():
    db.create_all()
    assert c.load_objects() == []
    with c.edit_objects() as objects:
        objects.append(dict(id='fixture', city='Test', name='Test', host='test.invalid', port=5000))
    assert c.load_objects()[0]['id'] == 'fixture'
"""
    env = dict(os.environ, KKM_DATA_DIR=str(tmp_path/'data'), KKM_LOG_DIR=str(tmp_path/'logs'))
    subprocess.run([sys.executable, '-c', code], cwd=root, env=env, check=True)
    assert not (tmp_path/'data/objects.json').exists()
    assert (tmp_path/'logs').is_dir()
