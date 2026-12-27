"""Private full recovery entry point; all data and keys below are synthetic."""
from copy import deepcopy
import base64
import hashlib
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import time

from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
from flask import Flask
import pytest

from scripts.verify_recovery_artifacts import verify_full_bundle
from templates.monitoring.backups import full_recovery_status

ROOT = Path(__file__).resolve().parents[1]
SECRET = 'SYNTHETIC-only-key-check'


def write_archive(path, files):
    with tarfile.open(path, 'w:gz') as tar:
        for directory in ('app/instance', 'app/static/uploads'):
            entry = tarfile.TarInfo(directory)
            entry.type = tarfile.DIRTYPE
            tar.addfile(entry)
        for name, value in files.items():
            entry = tarfile.TarInfo(name)
            entry.size = len(value)
            tar.addfile(entry, io.BytesIO(value))
    path.chmod(0o600)


def write_manifest(path, rows):
    path.write_text('verified:12\n' + ''.join(json.dumps(row) + '\n' for row in rows) + 'manifest-end\n')
    path.chmod(0o600)


@pytest.fixture()
def bundle(tmp_path):
    root = tmp_path / 'fixture'
    root.mkdir(mode=0o700)
    original = root / 'original.env'
    keys = [Fernet.generate_key() for _ in range(3)]
    vault, chat, marketing = [Fernet(key) for key in keys]

    def env(vault_key=keys[0], chat_key=keys[1], marketing_key=keys[2]):
        original.write_text(f'SECRET_KEY={SECRET}\nPASSWORD_VAULT_KEY={vault_key.decode()}\n'
                            f'CHAT_KEY_ENCRYPTION_KEY={chat_key.decode()}\nMARKETING_PUBLISH_KEY={marketing_key.decode()}\n')
        original.chmod(0o600)

    env()
    dump = root / 'production.dump'
    dump.write_bytes(b'PGDMP' + b'synthetic-only-candidate-dump' * 8)
    dump.chmod(0o600)
    name = 'fixture.vault'
    attachment = b'synthetic secret file'
    files = {'app/instance/documents/fixture.txt': b'fixture document',
             'app/static/uploads/documents/old.txt': b'legacy fixture',
             'app/instance/password_files/' + name: vault.encrypt(b'ITInventory-Vault-Attachment-v1\0' + name.encode() + b'\0' + attachment),
             'app/instance/helpdesk/' + 'a'*32: b'fixture ticket attachment',
             'app/instance/marketing-assets/' + 'b'*32: b'fixture marketing original',
             'app/instance/marketing-assets/' + 'b'*32 + '.preview.jpg': b'fixture preview',
             'app/static/uploads/screenshots/fixture.jpg': b'fixture screenshot',
             'app/static/uploads/time_tracking/entry.jpg': b'fixture time photo',
             'app/instance/avatars/user-1.jpg': b'fixture avatar'}
    archive = root / 'app-data.tar.gz'
    write_archive(archive, files)

    def enc(raw):
        return 'v2:' + vault.encrypt(raw).decode()

    private = X25519PrivateKey.generate()
    public = base64.b64encode(private.public_key().public_bytes_raw()).decode()
    rows = [
        dict(kind='document', path='documents/fixture.txt', size=len(files['app/instance/documents/fixture.txt'])),
        dict(kind='document', path='uploads/documents/old.txt', size=len(files['app/static/uploads/documents/old.txt'])),
        dict(kind='password_file', path=name, size=len(attachment)),
        dict(kind='helpdesk', path='a'*32, size=len(files['app/instance/helpdesk/'+'a'*32])),
        dict(kind='marketing_file', path='b'*32, size=len(files['app/instance/marketing-assets/'+'b'*32]),
             sha256=hashlib.sha256(files['app/instance/marketing-assets/'+'b'*32]).hexdigest(), media_kind='image'),
        dict(kind='screenshot', path='fixture.jpg', size=len(files['app/static/uploads/screenshots/fixture.jpg'])),
        dict(kind='avatar', path='user-1.jpg', id=1),
        dict(kind='time_photo', path='uploads/time_tracking/entry.jpg'),
        dict(kind='vault', token=enc(b'synthetic-password')),
        dict(kind='kkm', token=enc(b'{"id":"fixture-object"}'), id='fixture-object'),
        dict(kind='mfa', token=enc(b'totp:1:AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA'), id=1),
        dict(kind='chat', token=chat.encrypt(base64.b64encode(private.private_bytes_raw())).decode(),
             public_key=public, fingerprint=hashlib.sha256(public.encode()).hexdigest()),
        dict(kind='marketing_token', token=marketing.encrypt(b'synthetic-publication-token').decode()),
        dict(kind='chat_attachment', valid=True),
    ]
    manifest = root / 'full-manifest.jsonl'
    write_manifest(manifest, rows)
    return root, original, manifest, archive, files, rows, env


def test_restore_files_and_actual_key_binding(bundle, tmp_path):
    root, original, manifest, archive, files, rows, env = bundle
    before = {path.name: hashlib.sha256(path.read_bytes()).digest() for path in (original, manifest, archive)}
    assert verify_full_bundle(root, original, manifest, tmp_path, 64) == [9, 8, 4, 1, 0, 1, 1]
    assert not list(tmp_path.glob('restored-files-*'))
    assert before == {path.name: hashlib.sha256(path.read_bytes()).digest() for path in (original, manifest, archive)}

    # A different valid Fernet key is not proof of recovery.
    env(vault_key=Fernet.generate_key())
    with pytest.raises(InvalidToken):
        verify_full_bundle(root, original, manifest, tmp_path, 64)
    env(chat_key=Fernet.generate_key())
    with pytest.raises(InvalidToken):
        verify_full_bundle(root, original, manifest, tmp_path, 64)
    env(marketing_key=Fernet.generate_key())
    with pytest.raises(InvalidToken):
        verify_full_bundle(root, original, manifest, tmp_path, 64)
    env()

    altered = deepcopy(rows)
    altered[9]['id'] = 'another-object'
    write_manifest(manifest, altered)
    with pytest.raises(ValueError):
        verify_full_bundle(root, original, manifest, tmp_path, 64)
    altered = deepcopy(rows)
    altered[11]['fingerprint'] = '0'*64
    write_manifest(manifest, altered)
    with pytest.raises(ValueError):
        verify_full_bundle(root, original, manifest, tmp_path, 64)
    altered = deepcopy(rows)
    altered[-1]['valid'] = False
    write_manifest(manifest, altered)
    with pytest.raises(ValueError):
        verify_full_bundle(root, original, manifest, tmp_path, 64)
    write_manifest(manifest, rows)
    altered_files = dict(files)
    altered_files.pop('app/instance/documents/fixture.txt')
    write_archive(archive, altered_files)
    with pytest.raises(ValueError):
        verify_full_bundle(root, original, manifest, tmp_path, 64)
    altered_files = dict(files, **{'app/instance/marketing-assets/'+'b'*32: b'X'*len(files['app/instance/marketing-assets/'+'b'*32])})
    write_archive(archive, altered_files)
    with pytest.raises(ValueError):
        verify_full_bundle(root, original, manifest, tmp_path, 64)
    # Reject paths, links, duplicate names, and gzip corruption before recovery.
    altered_files = dict(files, **{'app/instance/../../escape': b'bad'})
    write_archive(archive, altered_files)
    with pytest.raises(ValueError):
        verify_full_bundle(root, original, manifest, tmp_path, 64)
    assert not (tmp_path / 'escape').exists()
    assert not list(tmp_path.glob('restored-files-*'))
    write_archive(archive, files)
    data = archive.read_bytes()
    archive.write_bytes(data[:-5])
    with pytest.raises((EOFError, OSError)):
        verify_full_bundle(root, original, manifest, tmp_path, 64)


def test_full_wrapper_isolated_docker_boundary_and_status(bundle, tmp_path):
    root, original, manifest, _, _, _, env = bundle
    project = tmp_path / 'project'
    project.mkdir()
    scripts = project / 'scripts'
    scripts.mkdir()
    for name in ('verify_postgres_restore.sh', 'restore_postgres_worker.sh', 'verify_recovery_artifacts.py'):
        (scripts / name).write_bytes((ROOT / 'scripts' / name).read_bytes())
    # The *actual* worker is exercised with PostgreSQL separately in CI. This
    # fixture checks the host command, stdin, private stdout and error boundary.
    docker = project / 'docker'
    docker.write_text("""#!/usr/bin/env bash
set -eu
case "$1" in
inspect) [[ "$*" == *fixture-postgres* ]]; printf 'sha256:%064d\\n' 0;;
image) printf '/var/lib/postgresql/data\\n';;
exec) [[ "$2" = fixture-postgres && "$*" == *'df -Pk'* ]]; printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\\nfixture 10000000 2000000 8000000 20%% /fixture\\n';;
run)
  [[ "$*" == *'--network none'* && "$*" == *'--read-only'* && "$*" == *'--pull=never'* && "$*" == *'--user postgres'* && "$*" == *'--tmpfs /var/lib/postgresql/data:'* ]]
  [[ "$*" != *'--mount '* && "$*" != *'--volume '* && "$*" != *'--publish '* && "$*" != *'--env '* && "$*" == *'-- --manifest' ]]
  [[ "$(head -c 5)" = PGDMP ]]
  cat "$FIXTURE_MANIFEST";;
*) exit 42;;
esac
""")
    docker.chmod(0o700)
    status = project / 'status'
    private = project / 'scratch'
    private.mkdir(mode=0o700)
    command = ['bash', str(scripts / 'verify_postgres_restore.sh'), '--bundle', str(root), str(original)]
    run_env = {**os.environ, 'PATH': f'{project}:/usr/bin:/bin', 'BACKUP_DIR': str(root),
               'BACKUP_STATUS_DIR': str(status), 'RESTORE_POSTGRES_CONTAINER': 'fixture-postgres',
               'RECOVERY_PYTHON': sys.executable, 'RECOVERY_SCRATCH_DIR': str(private),
               'RESTORE_FILE_SCRATCH_MIB': '64', 'FIXTURE_MANIFEST': str(manifest)}
    good = subprocess.run(command, check=False, env=run_env, capture_output=True)
    assert good.returncode == 0, good.stderr
    report = json.loads((status / 'full-restore-success.json').read_text())
    assert report['version'] == 1 and report['stage'] == 'restored' and report['tables'] == 12
    assert report['archive_files'] == 9 and report['vault_checks'] == 4 and report['chat_keys'] == 1
    assert not (status / 'restore-success.json').exists()
    assert not list(private.iterdir())
    assert SECRET.encode() not in good.stdout + good.stderr

    app = Flask('full-recovery')
    app.config.update(BACKUP_STATUS_DIR=status, RESTORE_MAX_AGE_HOURS=192)
    with app.app_context():
        assert full_recovery_status()['state'] == 'ok'
        env(chat_key=Fernet.generate_key())
        bad = subprocess.run(command, check=False, env=run_env, capture_output=True)
        assert bad.returncode == 25
        assert SECRET.encode() not in bad.stdout + bad.stderr
        assert not list(private.iterdir())
        assert full_recovery_status()['state'] == 'failed'
        assert json.loads((status / 'full-restore-success.json').read_text()) == report
        assert json.loads((status / 'full-restore-attempt.json').read_text())['stage'] == 'files'


def test_full_status_does_not_infer_recovery_from_db_only(tmp_path):
    app = Flask('status')
    app.config.update(BACKUP_STATUS_DIR=tmp_path, RESTORE_MAX_AGE_HOURS=192)
    now = int(time.time())
    report = dict(version=1, time=now, backup_time=now, bytes=54321, stage='restored', tables=12,
                  archive_files=1, file_refs=1, vault_checks=1, chat_keys=1, chat_unbacked=0,
                  marketing_keys=0, chat_attachments=0)
    with app.app_context():
        (tmp_path / 'restore-success.json').write_text(json.dumps(report))
        assert full_recovery_status()['state'] == 'unchecked'
        for change, state in (({}, 'ok'), ({'chat_unbacked': 1}, 'unchecked'), ({'vault_checks': 0}, 'unchecked'),
                              ({'backup_time': now-193*3600}, 'stale'), ({'version': True}, 'failed'),
                              ({'private': SECRET}, 'failed')):
            for name in ('attempt', 'success'):
                (tmp_path / f'full-restore-{name}.json').write_text(json.dumps({**report, **change}))
            result = full_recovery_status()
            assert result['state'] == state
            assert SECRET not in str(result)


def test_backup_user_priority_without_silent_admin_fallback(tmp_path):
    scripts = tmp_path / 'scripts'
    scripts.mkdir()
    script = scripts / 'backup_postgres.sh'
    script.write_bytes((ROOT / 'scripts' / script.name).read_bytes())
    # No real DB/network. The fake only records which explicit role was used.
    capture = tmp_path / 'role'
    dump = scripts / 'pg_dump'
    dump.write_text("""#!/bin/sh
set -eu
for arg in "$@"; do case "$arg" in --username=*) printf '%s\\n' "${arg#--username=}" >> "$ROLE_CAPTURE";; esac; done
[ "${FAIL_DUMP:-0}" = 0 ] || exit 7
printf 'fixture'
""")
    restore = scripts / 'pg_restore'
    restore.write_text('#!/bin/sh\nexit 0\n')
    dump.chmod(0o700)
    restore.chmod(0o700)
    env = dict(PATH=f'{scripts}:/usr/bin:/bin', BACKUP_MODE='local',
               POSTGRES_USER='old_admin_fixture', ROLE_CAPTURE=str(capture))
    dotenv = tmp_path / '.env'
    dotenv.write_text('SECRET_KEY=fixture\n')
    args = ['bash', str(script)]
    subprocess.run(args, env=env, check=True, capture_output=True)
    assert capture.read_text().splitlines() == ['old_admin_fixture']
    dotenv.write_text('BACKUP_POSTGRES_USER=backup_file_fixture\n')
    subprocess.run(args, env=env, check=True, capture_output=True)
    subprocess.run(args, env={**env, 'BACKUP_POSTGRES_USER': 'backup_env_fixture'}, check=True, capture_output=True)
    bad = subprocess.run(args, env={**env, 'FAIL_DUMP': '1'}, check=False, capture_output=True)
    assert bad.returncode == 7
    assert capture.read_text().splitlines() == [
        'old_admin_fixture', 'backup_file_fixture', 'backup_env_fixture', 'backup_file_fixture']
