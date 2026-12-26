#!/usr/bin/env python3
"""Read-only sanity check of the updater's private backup bundle.

Does not extract, execute dotenv, decrypt real data, or validate PostgreSQL
restore. Use verify_postgres_restore.sh for a real isolated DB rehearsal.
"""
import argparse
import base64
import gzip
from pathlib import Path, PurePosixPath
import re
import stat
import tarfile

ROOTS = ('app/instance', 'app/static/uploads', 'app/templates/kkm/kkm_data', 'app/templates/kkm/logs', 'app/logs')
REQUIRED_KEYS = ('SECRET_KEY', 'PASSWORD_VAULT_KEY', 'CHAT_KEY_ENCRYPTION_KEY')


def _private_file(path):
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_mode & 0o077:
        raise ValueError('not a private file')


def verify_keys(env_file):
    _private_file(env_file)
    values = {}
    with env_file.open(encoding='utf-8') as stream:
        data = stream.read(1024 * 1024 + 1)
    if len(data) > 1024 * 1024:
        raise ValueError('env too large')
    for line in data.splitlines():
        match = re.fullmatch(r'\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*', line)
        if not match or match[1] not in REQUIRED_KEYS:
            continue
        key, value = match.groups()
        if key in values:
            raise ValueError('duplicate key')
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ('"', "'"):
            value = value[1:-1]
        if not value or '${' in value:
            raise ValueError('invalid key')
        values[key] = value
    if set(values) != set(REQUIRED_KEYS):
        raise ValueError('missing key')
    for key in REQUIRED_KEYS[1:]:
        if len(base64.b64decode(values[key], altchars=b'-_', validate=True)) != 32:
            raise ValueError('invalid key format')


def verify_bundle(backup_dir, env_file):
    dump = backup_dir / 'production.dump'
    archive = backup_dir / 'app-data.tar.gz'
    for path in (dump, archive):
        _private_file(path)
    with dump.open('rb') as stream:
        if stream.read(5) != b'PGDMP' or dump.stat().st_size <= 100:
            raise ValueError('invalid dump header')
    verify_keys(env_file)
    names = set()
    roots = set()
    files = 0
    # Consume the full stream, including gzip CRC, without writing any files.
    with gzip.open(archive, 'rb') as stream:
        with tarfile.open(fileobj=stream, mode='r|') as tar:
            for member in tar:
                path = PurePosixPath(member.name)
                name = str(path)
                if path.is_absolute() or '..' in path.parts or '\\' in name or name in names:
                    raise ValueError('unsafe archive path')
                names.add(name)
                root = next((root for root in ROOTS if name == root or name.startswith(root + '/')), None)
                if root is None or not (member.isdir() or member.isfile()):
                    raise ValueError('unexpected archive entry')
                if name == root:
                    if not member.isdir():
                        raise ValueError('invalid root')
                    roots.add(root)
                if member.isfile():
                    files += 1
                    with tar.extractfile(member) as content:
                        while content.read(1024 * 1024):
                            pass
        while stream.read(1024 * 1024):
            pass
    if not set(ROOTS[:2]).issubset(roots):
        raise ValueError('missing required application volumes')
    return files


def main():
    parser = argparse.ArgumentParser(description='Read-only sanity check of a private updater recovery bundle')
    parser.add_argument('backup_dir', type=Path)
    parser.add_argument('original_env_file', type=Path, help='protected file with the original keys; never share it')
    args = parser.parse_args()
    try:
        count = verify_bundle(args.backup_dir, args.original_env_file)
    except (OSError, EOFError, ValueError, tarfile.TarError):
        print('Recovery bundle incomplete, unreadable, unsafe or not private. No data changed.')
        return 1
    print(f'Recovery artifact sanity check passed: {count} files, both persistent volumes and required key formats. No restore or decryption performed.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
