"""Read-only bounded storage metadata. Never expose mount paths or enumerate files."""
import json
import os
from pathlib import Path
import time

from flask import current_app

from templates.monitoring.health_state import status

MIB = 1024 * 1024


def space_status(name, total, free):
    if type(total) is not int or type(free) is not int or not 0 <= free <= total < 2**63 or not total:
        return status(name, 'unchecked', 'warning', 'Нет данных о свободном месте', 'Проверьте доступность хранилища и его отчёта.')
    percent = free / total * 100
    detail = f'Доступно {free / (1024 ** 3):.2f} ГиБ ({percent:.1f} %).'
    if free < 256 * MIB or percent < 3:
        return status(name, 'failed', 'danger', 'Критически мало места', detail)
    if free < 1024 * MIB or percent < 10:
        return status(name, 'low', 'warning', 'Мало места', detail)
    return status(name, 'ok', 'success', 'Свободного места достаточно', detail)


def application_storage():
    results = []
    # The actual application's instance and uploads directories, not arbitrary
    # request parameters or Docker device names. f_bavail respects reserved space.
    for name, path in (('Данные приложения', current_app.instance_path),
                       ('Пользовательские вложения', Path(current_app.static_folder) / 'uploads')):
        try:
            data = os.statvfs(path)
            result = space_status(name, data.f_blocks * data.f_frsize, data.f_bavail * data.f_frsize)
        except (OSError, ValueError, TypeError):
            result = space_status(name, None, None)
        results.append(result)
    return results


def host_storage():
    names = [('Хранилище резервных копий', 'backup'), ('Том PostgreSQL', 'postgres')]
    try:
        with (Path(current_app.config['BACKUP_STATUS_DIR']) / 'storage.json').open('rb') as stream:
            report = json.loads(stream.read(1024))
        now = time.time()
        hours = int(current_app.config.get('STORAGE_MAX_AGE_HOURS', '4'))
        if (not 1 <= hours <= 8760 or not isinstance(report, dict) or type(report.get('time')) is not int
                or not 0 < report['time'] <= now + 60):
            raise ValueError
        for _, key in names:
            total, free = report.get(f'{key}_total'), report.get(f'{key}_free')
            if not ((total is None and free is None) or (type(total) is int and type(free) is int and 0 <= free <= total < 2**63 and total > 0)):
                raise ValueError
    except FileNotFoundError:
        return [status(name, 'unchecked', 'warning', 'Нет отчёта хоста', 'Запустите задание контроля места на сервере.') for name, _ in names]
    except (OSError, ValueError, TypeError):
        return [status(name, 'failed', 'danger', 'Некорректный отчёт хоста', 'Проверьте задание контроля места.') for name, _ in names]
    if now - report['time'] > hours * 3600:
        return [status(name, 'stale', 'warning', 'Отчёт устарел', f'Последняя проверка старше {hours} ч. Свободное место сейчас неизвестно.') for name, _ in names]
    return [space_status(name, report.get(f'{key}_total'), report.get(f'{key}_free')) for name, key in names]
