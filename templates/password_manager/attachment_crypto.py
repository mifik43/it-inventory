"""Authenticated file storage with resumable, non-destructive legacy conversion."""
import os
import stat
import tempfile
from pathlib import Path

from cryptography.fernet import InvalidToken
from flask import current_app

from .crypto import vault_cipher

SUFFIX = '.vault'
MAX_ATTACHMENT_SIZE = 20 * 1024 * 1024
MAX_ENCRYPTED_SIZE = 30 * 1024 * 1024
MAX_ENTRY_FILES = 20
MAX_ENTRY_BYTES = 100 * 1024 * 1024
MAX_OWNER_FILES = 200
MAX_OWNER_BYTES = 500 * 1024 * 1024


def private_file(name):
    if not name or Path(name).name != name or name in ('.', '..'):
        raise ValueError('Недопустимый путь вложения.')
    directory = Path(current_app.instance_path) / 'password_files'
    if directory.is_symlink():
        raise ValueError('Недопустимый каталог вложений.')
    return directory / name


def _read(path, maximum):
    # Never follow a symlink introduced on the host into another private file.
    fd = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
    with os.fdopen(fd, 'rb') as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > maximum:
            raise ValueError('Недопустимое вложение.')
        content = stream.read(maximum + 1)
    if len(content) > maximum:
        raise ValueError('Недопустимое вложение.')
    return content


def _binding(name):
    return b'ITInventory-Vault-Attachment-v1\x00' + name.encode('utf-8') + b'\x00'


def decrypt_attachment(name):
    if not name.endswith(SUFFIX):
        raise ValueError('Вложение ещё не мигрировано.')
    try:
        payload = vault_cipher().decrypt(_read(private_file(name), MAX_ENCRYPTED_SIZE))
    except InvalidToken:
        raise ValueError('Вложение не прошло проверку целостности или ключ неверен.') from None
    binding = _binding(name)
    if not payload.startswith(binding):
        raise ValueError('Вложение не соответствует записи.')
    content = payload[len(binding):]
    if len(content) > MAX_ATTACHMENT_SIZE:
        raise ValueError('Вложение слишком велико.')
    return content


def persist_attachment(name, content):
    if not name.endswith(SUFFIX) or len(content) > MAX_ATTACHMENT_SIZE:
        raise ValueError('Недопустимое вложение.')
    path = private_file(name)
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    if path.parent.is_symlink():
        raise ValueError('Недопустимый каталог вложений.')
    token = vault_cipher().encrypt(_binding(name) + content)
    with tempfile.NamedTemporaryFile(dir=path.parent, mode='wb', delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(token)
            stream.flush()
            os.fsync(stream.fileno())
            # Never overwrite an existing encrypted copy; same-filesystem link
            # creates the final file atomically and with restrictive 0600 mode.
            os.link(temporary, path)
            _sync_directory(path.parent)
        finally:
            temporary.unlink(missing_ok=True)


def _sync_directory(directory):
    fd = os.open(directory, os.O_RDONLY | getattr(os, 'O_DIRECTORY', 0))
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _remove_plaintext(name):
    """Clean up a committed legacy copy only after matching verified plaintext."""
    if not name.endswith(SUFFIX):
        return
    old = private_file(name[:-len(SUFFIX)])
    if not old.exists() and not old.is_symlink():
        return
    original = _read(old, MAX_ATTACHMENT_SIZE)
    if original != decrypt_attachment(name):
        raise ValueError('Старая и зашифрованная копии вложения не совпадают.')
    old.unlink()
    _sync_directory(old.parent)


def migrate_attachments():
    """Retain the original until the DB points to a durable encrypted copy.

    If interrupted, the deterministic destination is verified and reused. If
    interrupted after commit, the remaining legacy copy is verified and removed
    on the next run. No plaintext fallback is used by downloads.
    """
    from models import PasswordAttachment, db
    last = -9223372036854775808
    deferred = 0
    try:
        while True:
            row = PasswordAttachment.query.filter(PasswordAttachment.id > last).order_by(PasswordAttachment.id).with_for_update().first()
            if row is None:
                db.session.rollback()
                if deferred:
                    current_app.logger.warning('Миграция вложений: %s файлов отсутствуют; восстановите том и повторите запуск. Скачивание недоступно.', deferred)
                return
            last = row.id
            name = row.file_path
            if not name.endswith(SUFFIX):
                try:
                    content = _read(private_file(name), MAX_ATTACHMENT_SIZE)
                except FileNotFoundError:
                    # A restore rehearsal may have DB metadata but not the
                    # persistent file volume. Leave the row untouched.
                    deferred += 1
                    db.session.rollback()
                    continue
                target = name + SUFFIX
                try:
                    persist_attachment(target, content)
                except FileExistsError:
                    if decrypt_attachment(target) != content:
                        raise ValueError('Конфликт копий вложения.')
                row.file_path = target
                row.file_size = len(content)
                db.session.commit()
                name = target
            else:
                db.session.rollback()
                target = private_file(name)
                if not target.exists() and not target.is_symlink():
                    deferred += 1
                    continue
            try:
                _remove_plaintext(name)
            except FileNotFoundError:
                # Another startup worker may have finished verified cleanup.
                if private_file(name[:-len(SUFFIX)]).exists():
                    raise
    except Exception:
        db.session.rollback()
        raise RuntimeError('Миграция вложений не завершена. Проверьте прежний ключ и резервную копию.') from None
