import hashlib
import hmac
import os
import re
import stat
from pathlib import Path
from uuid import uuid4

from flask import current_app, request

from models import TicketAttachment

EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp', '.pdf', '.txt', '.log'}
MAX_BYTES = 10 * 1024 * 1024


def directory():
    return Path(current_app.instance_path) / 'helpdesk'


def attachment_name(upload):
    name = Path(upload.filename.replace('\\', '/')).name.strip()
    if not name.isprintable() or len(name) > 200 or Path(name).suffix.lower() not in EXTENSIONS:
        raise ValueError('Проверьте имя и формат файла. Допустимы PNG, JPEG, WebP, PDF, TXT и LOG.')
    return name


def signature(stream):
    digest = hashlib.sha256()
    size = 0
    while chunk := stream.read(65536):
        size += len(chunk)
        if size > MAX_BYTES:
            raise ValueError('Размер каждого файла не должен превышать 10 МБ.')
        digest.update(chunk)
    if not size:
        raise ValueError('Нельзя приложить пустой файл.')
    return size, digest.digest()


def same_uploaded_files(event):
    """An exact, bounded replay of an already authorized event's attachments.

    Call only after the ticket, event function, author and request payload
    have been checked. The upload streams can be consumed because a replay
    never creates files. Missing or damaged originals fail closed.
    """
    incoming = [upload for upload in request.files.getlist('attachments') if upload.filename]
    saved = event.attachments  # original submission order, by attachment ID
    if len(incoming) != len(saved) or len(incoming) > 5:
        return False
    try:
        # Validate metadata across the entire ordered list before reading files.
        for upload, attachment in zip(incoming, saved, strict=True):
            if (attachment_name(upload) != attachment.filename
                    or not isinstance(attachment.size_bytes, int)
                    or not 1 <= attachment.size_bytes <= MAX_BYTES
                    or not re.fullmatch(r'[0-9a-f]{32}', attachment.storage_key or '')):
                return False
        for upload, attachment in zip(incoming, saved, strict=True):
            size, digest = signature(upload.stream)
            if size != attachment.size_bytes:
                return False
            path = directory().resolve() / attachment.storage_key
            if path.is_symlink() or not path.is_file():
                return False
            # Server-generated storage keys contain no path components. On
            # POSIX also defend against symlink replacement and FIFOs.
            flags = os.O_RDONLY | getattr(os, 'O_BINARY', 0) | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0)
            with os.fdopen(os.open(path, flags), 'rb') as original:
                info = os.fstat(original.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                    return False
                stored_size, stored_digest = signature(original)
                after = os.fstat(original.fileno())
                # Do not acknowledge an original that changed during reading
                # or that has since been replaced at its storage path.
                current = path.stat(follow_symlinks=False)
                if (after.st_mtime_ns != info.st_mtime_ns or after.st_size != size
                        or not stat.S_ISREG(current.st_mode)
                        or (current.st_dev, current.st_ino, current.st_mtime_ns, current.st_size)
                        != (after.st_dev, after.st_ino, after.st_mtime_ns, after.st_size)):
                    return False
            if stored_size != size or not hmac.compare_digest(digest, stored_digest):
                return False
    except (OSError, ValueError, TypeError, RuntimeError):
        return False
    return True


def save_files(event, created_paths):
    files = [f for f in request.files.getlist('attachments') if f.filename]
    if len(files) > 5:
        raise ValueError('Можно приложить до пяти файлов за раз.')
    for upload in files:
        name = attachment_name(upload)
        directory().mkdir(parents=True, exist_ok=True)
        path = directory() / uuid4().hex
        with path.open('xb') as output:
            created_paths.append(path)
            while chunk := upload.stream.read(65536):
                if output.tell() + len(chunk) > MAX_BYTES:
                    raise ValueError('Размер каждого файла не должен превышать 10 МБ.')
                output.write(chunk)
            size = output.tell()
            if not size:
                raise ValueError('Нельзя приложить пустой файл.')
        event.attachments.append(TicketAttachment(filename=name, storage_key=path.name, size_bytes=size))
