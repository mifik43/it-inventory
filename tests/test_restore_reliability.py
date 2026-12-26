import json
from datetime import datetime, timezone
from email.message import Message
from pathlib import Path
import subprocess
import time
from unittest.mock import Mock

from flask import Flask

from scripts.check_external_health import health_url, healthy
from templates.monitoring.backups import restore_status
from templates.monitoring.storage import host_storage, space_status


ROOT = Path(__file__).resolve().parents[1]


def test_restore_status_independent_from_toc(tmp_path):
    app = Flask('restore-status')
    app.config.update(BACKUP_STATUS_DIR=tmp_path, RESTORE_MAX_AGE_HOURS=192)
    now = int(time.time())
    ok = {'time': now, 'backup_time': now - 3600, 'bytes': 12000, 'stage': 'restored', 'tables': 12}
    with app.app_context():
        assert restore_status()['state'] == 'unchecked'
        (tmp_path / 'restore-success.json').write_text(json.dumps(ok))
        assert restore_status()['state'] == 'unchecked'
        (tmp_path / 'restore-attempt.json').write_text(json.dumps(ok))
        assert restore_status()['state'] == 'ok'
        older = {**ok, 'backup_time': now - 193 * 3600}
        for name in ('restore-attempt', 'restore-success'):
            (tmp_path / f'{name}.json').write_text(json.dumps(older))
        assert restore_status()['state'] == 'stale'
        failed = {**ok, 'stage': 'counts', 'tables': 0}
        (tmp_path / 'restore-attempt.json').write_text(json.dumps(failed))
        assert restore_status()['state'] == 'failed' and 'сверка' in restore_status()['title']
        (tmp_path / 'restore-success.json').write_text('{"secret":"not for output"}')
        assert restore_status()['state'] == 'failed' and 'secret' not in str(restore_status())


def test_storage_reports_missing_stale_low_full(tmp_path):
    gib = 1024**3
    assert space_status('test', 20*gib, 3*gib)['state'] == 'ok'
    assert space_status('test', 20*gib, gib)['state'] == 'low'
    assert space_status('test', 20*gib, 1)['state'] == 'failed'
    assert space_status('test', 20*gib, 21*gib)['state'] == 'unchecked'
    app = Flask('storage-status')
    app.config.update(BACKUP_STATUS_DIR=tmp_path, STORAGE_MAX_AGE_HOURS=4)
    now = int(time.time())
    report = {'time': now, 'backup_total': 20*gib, 'backup_free': 1, 'postgres_total': 50*gib, 'postgres_free': 10*gib}
    with app.app_context():
        assert all(item['state'] == 'unchecked' for item in host_storage())
        (tmp_path / 'storage.json').write_text(json.dumps(report))
        assert [item['state'] for item in host_storage()] == ['failed', 'ok']
        (tmp_path / 'storage.json').write_text(json.dumps({**report, 'time': now - 5*3600}))
        assert all(item['state'] == 'stale' for item in host_storage())
        (tmp_path / 'storage.json').write_text(json.dumps({**report, 'backup_free': 'private'}))
        assert all(item['state'] == 'failed' for item in host_storage())


def test_external_probe_exact_tls_health_and_no_secrets():
    assert health_url('https://fixture.invalid/') == 'https://fixture.invalid/healthz'
    for invalid in ('http://fixture.invalid', 'https://a:b@fixture.invalid/', 'https://fixture.invalid/other', 'https://fixture.invalid/?secret=yes'):
        opener = Mock()
        assert healthy(invalid, opener=opener) is False
        opener.open.assert_not_called()
    headers = Message()
    headers['Content-Type'] = 'application/json'
    response = Mock(status=200, headers=headers)
    opener = Mock()
    opener.open.return_value.__enter__ = Mock(return_value=response)
    opener.open.return_value.__exit__ = Mock(return_value=False)
    response.read.return_value = b'{"status":"ok"}'
    assert healthy('https://fixture.invalid', opener=opener)
    req = opener.open.call_args.args[0]
    assert req.full_url == 'https://fixture.invalid/healthz' and not req.has_header('Authorization')
    response.read.return_value = b'{"status":"unavailable"}'
    assert not healthy('https://fixture.invalid', opener=opener)
    response.read.return_value = b'{"status":"ok","debug":"private"}'
    assert not healthy('https://fixture.invalid', opener=opener)
    response.status = 302
    assert not healthy('https://fixture.invalid', opener=opener)


def test_host_verifier_docker_boundary_and_failed_attempt(tmp_path):
    root = tmp_path / 'project'
    scripts = root / 'scripts'
    scripts.mkdir(parents=True)
    for name in ('verify_postgres_restore.sh', 'restore_postgres_worker.sh'):
        (scripts / name).write_bytes((ROOT / 'scripts' / name).read_bytes())
    backup = root / 'backups'
    backup.mkdir(mode=0o700)
    name = datetime.now(timezone.utc).strftime('it_inventory_%Y%m%dT%H%M%SZ.dump')
    archive = backup / name
    archive.write_text('fixture-only-archive')
    archive.chmod(0o600)
    status_dir = root / 'status'
    fake = root / 'docker'
    fake.write_text('''#!/usr/bin/env bash
set -eu
case "$1" in
inspect) [[ "$*" == *'fixture-postgres' ]]; printf 'sha256:%064d\\n' 0;;
image) printf '/var/lib/postgresql/data\\n';;
exec) [[ "$2" = fixture-postgres && "$*" == *'df -Pk'* ]]; printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\nfixture 10000000 2000000 8000000 20%% /fixture\\n';;
run)
  [[ "$*" == *'--network none'* && "$*" == *'--read-only'* && "$*" == *'--pull=never'* && "$*" == *'--user postgres'* && "$*" == *'--tmpfs /var/lib/postgresql/data:'* ]]
  [[ "$*" != *'--mount '* && "$*" != *'--volume '* && "$*" != *'--publish '* && "$*" != *'--env '* ]]
  [[ "$(cat)" = 'fixture-only-archive' ]]
  [[ "${FAIL_RESTORE:-0}" = 0 ]] || exit 23
  printf 'verified:12\\n';;
*) exit 42;;
esac
''')
    fake.chmod(0o700)
    env = dict(PATH=f'{root}:/usr/bin:/bin', BACKUP_DIR=str(backup), BACKUP_STATUS_DIR=str(status_dir), RESTORE_POSTGRES_CONTAINER='fixture-postgres')
    command = ['bash', str(scripts / 'verify_postgres_restore.sh')]
    assert subprocess.run([*command, '--storage-only'], env=env, capture_output=True).returncode == 0
    assert json.loads((status_dir / 'storage.json').read_text())['postgres_free'] == 8000000 * 1024
    assert not (status_dir / 'restore-attempt.json').exists()
    success = subprocess.run(command, env=env, capture_output=True)
    assert success.returncode == 0, success.stderr
    result = json.loads((status_dir / 'restore-success.json').read_text())
    assert result['stage'] == 'restored' and result['tables'] == 12
    assert (status_dir / 'restore-success.json').stat().st_mode & 0o777 == 0o644
    failed = subprocess.run(command, env={**env, 'FAIL_RESTORE': '1'}, capture_output=True)
    assert failed.returncode == 23 and b'fixture-only-archive' not in failed.stdout + failed.stderr
    assert json.loads((status_dir / 'restore-success.json').read_text()) == result
    assert json.loads((status_dir / 'restore-attempt.json').read_text())['stage'] == 'counts'
    archive.chmod(0o644)
    assert subprocess.run(command, env=env, capture_output=True).returncode == 20


def test_recovery_artifact_sanity_and_synthetic_files_keys(tmp_path, monkeypatch):
    import io
    import tarfile
    from cryptography.fernet import Fernet
    from scripts.verify_recovery_artifacts import verify_bundle
    from templates.password_manager.crypto import encrypt_password, decrypt_password
    from templates.chat.delivery import key_vault

    backup = tmp_path / 'bundle'
    backup.mkdir(mode=0o700)
    env_file = backup / 'original.env'
    vault_key = Fernet.generate_key().decode()
    chat_key = Fernet.generate_key().decode()
    env_file.write_text(f'SECRET_KEY=synthetic-secret-fixture\nPASSWORD_VAULT_KEY={vault_key}\nCHAT_KEY_ENCRYPTION_KEY={chat_key}\n')
    env_file.chmod(0o600)
    monkeypatch.setenv('PASSWORD_VAULT_KEY', vault_key)
    monkeypatch.setenv('CHAT_KEY_ENCRYPTION_KEY', chat_key)
    app = Flask('recovery-fixture')
    with app.app_context():
        ciphertext = encrypt_password('synthetic-password').encode()
        chat_ciphertext = key_vault().encrypt(b'synthetic-chat-private-key')
    # Only an archive-header fixture: actual SQL restore is covered by the
    # networkless PostgreSQL CI exercise, never by this sanity test.
    dump = backup / 'production.dump'
    dump.write_bytes(b'PGDMP' + b'fixture' * 40)
    dump.chmod(0o600)
    archive = backup / 'app-data.tar.gz'
    with tarfile.open(archive, 'w:gz') as tar:
        for root in ('app/instance', 'app/static/uploads'):
            entry = tarfile.TarInfo(root)
            entry.type = tarfile.DIRTYPE
            tar.addfile(entry)
        for path, data in [('app/instance/vault-fixture', ciphertext), ('app/instance/chat-fixture', chat_ciphertext), ('app/static/uploads/file-fixture', b'\x00fixture attachment\xff')]:
            entry = tarfile.TarInfo(path)
            entry.size = len(data)
            tar.addfile(entry, io.BytesIO(data))
    archive.chmod(0o600)
    assert verify_bundle(backup, env_file) == 3
    # Actual recovery of synthetic files into a *new* directory, never live.
    new_root = tmp_path / 'new-root'
    new_root.mkdir()
    with tarfile.open(archive, 'r:gz') as tar:
        tar.extractall(new_root, filter='data')
    assert (new_root / 'app/static/uploads/file-fixture').read_bytes() == b'\x00fixture attachment\xff'
    monkeypatch.setenv('PASSWORD_VAULT_KEY', Fernet.generate_key().decode())
    import pytest
    with pytest.raises(ValueError):
        decrypt_password((new_root / 'app/instance/vault-fixture').read_text())
    # Restore original secrets from the protected source and use the recovered encrypted bytes.
    for line in env_file.read_text().splitlines():
        key, value = line.split('=', 1)
        monkeypatch.setenv(key, value)
    with app.app_context():
        assert decrypt_password((new_root / 'app/instance/vault-fixture').read_text()) == 'synthetic-password'
        assert key_vault().decrypt((new_root / 'app/instance/chat-fixture').read_bytes()) == b'synthetic-chat-private-key'
    env_file.chmod(0o644)
    with pytest.raises(ValueError):
        verify_bundle(backup, env_file)
    env_file.chmod(0o600)
    with tarfile.open(archive, 'w:gz') as tar:
        entry = tarfile.TarInfo('../outside')
        entry.size = 1
        tar.addfile(entry, io.BytesIO(b'x'))
    with pytest.raises(ValueError):
        verify_bundle(backup, env_file)
    assert not (tmp_path / 'outside').exists()
