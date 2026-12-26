from pathlib import Path
from uuid import uuid4

from flask import current_app, request

from models import TicketAttachment

EXTENSIONS = {'.png', '.jpg', '.jpeg', '.webp', '.pdf', '.txt', '.log'}
MAX_BYTES = 10 * 1024 * 1024


def directory():
    return Path(current_app.instance_path) / 'helpdesk'


def save_files(event, created_paths):
    files = [f for f in request.files.getlist('attachments') if f.filename]
    if len(files) > 5:
        raise ValueError('Можно приложить до пяти файлов за раз.')
    for upload in files:
        name = Path(upload.filename.replace('\\', '/')).name.strip()
        if not name.isprintable() or len(name) > 200 or Path(name).suffix.lower() not in EXTENSIONS:
            raise ValueError('Проверьте имя и формат файла. Допустимы PNG, JPEG, WebP, PDF, TXT и LOG.')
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
