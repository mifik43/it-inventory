import json
from pathlib import Path
import shutil
import subprocess
import time

from flask import Flask, g
from jinja2 import ChoiceLoader, DictLoader

from templates.monitoring.backups import backup_status
from templates.monitoring.db_monitoring import bluprint_db_monitoring
from templates.roles.permissions import Permissions as P


def test_backup_job_reports_success_failure_and_age(tmp_path):
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    script = scripts / 'backup_postgres.sh'
    shutil.copy(Path(__file__).resolve().parents[1] / 'scripts' / script.name, script)
    (tmp_path / '.env').write_text('SECRET_KEY=private')
    for command, output in [('pg_dump', 'printf "fake dump"'), ('pg_restore', 'exit "${VERIFY_EXIT:-0}"')]:
        executable = scripts / command
        executable.write_text('#!/bin/sh\n' + output + '\n')
        executable.chmod(0o700)
    env = dict(PATH=f'{scripts}:/usr/bin:/bin', POSTGRES_USER='test', BACKUP_MODE='local')
    status_dir = tmp_path / 'backup-status'
    app = Flask('backups')
    app.config.update(BACKUP_STATUS_DIR=status_dir, BACKUP_MAX_AGE_HOURS='36')
    with app.app_context():
        assert backup_status()['level'] == 'warning'
        subprocess.run(['bash', str(script)], env=env, check=True)
        status = backup_status()
        assert status['level'] == 'success' and '9 байт' in status['detail']
        success = status_dir / 'success.json'
        data = json.loads(success.read_text())
        assert set(data) == {'time', 'stage', 'bytes'}
        assert success.stat().st_mode & 0o777 == 0o644
        assert status_dir.stat().st_mode & 0o777 == 0o755
        assert list((tmp_path / 'backups').glob('*.dump'))[0].stat().st_mode & 0o777 == 0o600
        failed = subprocess.run(['bash', str(script)], env={**env, 'VERIFY_EXIT': '2'})
        assert failed.returncode == 2
        status = backup_status()
        assert status['level'] == 'danger' and 'проверка оглавления' in status['title']
        assert json.loads(success.read_text()) == data
        assert not list((tmp_path / 'backups').glob('*.partial'))
        assert len(list((tmp_path / 'backups').glob('*.dump'))) == 1
        data['time'] = int(time.time()) - 37 * 3600
        for file in status_dir.glob('*.json'):
            file.write_text(json.dumps(data))
        assert 'старше 36 ч' in backup_status()['title']
        success.write_text('broken')
        assert backup_status()['level'] == 'danger'


def test_database_monitor_permissions(tmp_path):
    app = Flask('backup-view', root_path=str(Path(__file__).resolve().parents[1]))
    app.config.update(SECRET_KEY='test', BACKUP_STATUS_DIR=tmp_path, BACKUP_MAX_AGE_HOURS=36)
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '{% block content %}{% endblock %}'}), app.jinja_loader])
    app.register_blueprint(bluprint_db_monitoring)
    rights = [P.monitoring_read]

    @app.before_request
    def role():
        g._cached_permissions = rights

    client = app.test_client()
    assert client.get('/monitoring/db/').status_code == 403
    rights.append(P.roles_manage)
    assert client.get("/monitoring/db/").status_code == 403
    rights.append(P.organizations_manage_all)
    assert 'Нет полного отчёта' in client.get('/monitoring/db/').text
