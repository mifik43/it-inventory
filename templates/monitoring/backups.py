"""Read the backup job's status without opening the backup directory."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time

from flask import current_app

STAGES = {'config': 'проверка настроек', 'storage': 'сохранение файла', 'dump': 'создание копии',
          'verify': 'проверка оглавления', 'retention': 'очистка старых файлов'}
MOSCOW = timezone(timedelta(hours=3))


def _read(directory, name, now):
    try:
        with (directory / name).open('rb') as stream:
            data = json.loads(stream.read(1024))
    except FileNotFoundError:
        return None
    if (not isinstance(data, dict) or type(data.get('time')) is not int or not 0 < data['time'] <= now + 60
            or type(data.get('bytes')) is not int or data['bytes'] < 0
            or data.get('stage') not in (*STAGES, 'verified')
            or (data['stage'] == 'verified' and not data['bytes'])):
        raise ValueError('Invalid backup metadata')
    return data


def _date(record):
    return datetime.fromtimestamp(record['time'], MOSCOW).strftime('%d.%m.%Y %H:%M МСК')


def backup_status():
    directory = Path(current_app.config['BACKUP_STATUS_DIR'])
    now = time.time()
    try:
        hours = int(current_app.config['BACKUP_MAX_AGE_HOURS'])
        if not 1 <= hours <= 8760:
            raise ValueError
        last = _read(directory, 'success.json', now)
        attempt = _read(directory, 'attempt.json', now)
        if last and last['stage'] != 'verified':
            raise ValueError
    except (OSError, ValueError, TypeError):
        return dict(state='failed', level='danger', title='Не удалось прочитать статус', detail='Проверьте каталог состояния и настройки.')
    info = (f"Последняя успешная копия · {_date(last)} · {last['bytes']:,} байт".replace(',', ' ')
            if last else 'Нет данных об успешных копиях.')
    if attempt and attempt['stage'] != 'verified':
        return dict(state='failed', level='danger', title=f"Ошибка · {STAGES[attempt['stage']]} · {_date(attempt)}", detail=info)
    if not last or not attempt:
        return dict(state='unchecked', level='warning', title='Нет полного отчёта', detail=info)
    if now - last['time'] > hours * 3600:
        return dict(state='stale', level='warning', title=f'Копия старше {hours} ч', detail=info)
    return dict(state='ok', level='success', title='Оглавление архива проверено', detail=info)
