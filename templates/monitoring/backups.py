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


RESTORE_STAGES = {'config': 'проверка настроек', 'archive': 'проверка архива',
                  'isolation': 'запуск изолированной PostgreSQL', 'restore': 'восстановление',
                  'counts': 'сверка записей'}


def _restore_report(directory, name, now):
    try:
        with (directory / name).open('rb') as stream:
            record = json.loads(stream.read(1024))
    except FileNotFoundError:
        return None
    if (not isinstance(record, dict) or type(record.get('time')) is not int or not 0 < record['time'] <= now + 60
            or type(record.get('backup_time')) is not int or not 0 <= record['backup_time'] <= record['time'] + 60
            or type(record.get('bytes')) is not int or not 0 <= record['bytes'] < 2**63
            or type(record.get('tables')) is not int or not 0 <= record['tables'] <= 1000
            or record.get('stage') not in (*RESTORE_STAGES, 'restored')
            or (record['stage'] == 'restored' and (not record['backup_time'] or not record['bytes'] or record['tables'] != 12))):
        raise ValueError('Invalid restore metadata')
    return record


def restore_status():
    directory = Path(current_app.config['BACKUP_STATUS_DIR'])
    now = time.time()
    try:
        hours = int(current_app.config.get('RESTORE_MAX_AGE_HOURS', '192'))
        if not 1 <= hours <= 8760:
            raise ValueError
        last = _restore_report(directory, 'restore-success.json', now)
        attempt = _restore_report(directory, 'restore-attempt.json', now)
        if last and last['stage'] != 'restored':
            raise ValueError
    except (OSError, ValueError, TypeError):
        return dict(state='failed', level='danger', title='Повреждён отчёт восстановления', detail='Проверьте журнал задания.')
    info = (f"Проверено: {_date(last)}. Архив от {_date({'time': last['backup_time']})}; "
            f"сверены записи в {last['tables']} таблицах." if last else 'Нет подтверждённого пробного восстановления.')
    if attempt and attempt['stage'] != 'restored':
        return dict(state='failed', level='danger', title=f"Ошибка · {RESTORE_STAGES[attempt['stage']]} · {_date(attempt)}", detail=info)
    if not last or not attempt or last != attempt:
        return dict(state='unchecked', level='warning', title='Нет полного отчёта восстановления', detail=info)
    if now - min(last['time'], last['backup_time']) > hours * 3600:
        return dict(state='stale', level='warning', title=f'Проверенный архив или проверка старше {hours} ч', detail=info)
    return dict(state='ok', level='success', title='Изолированное восстановление прошло', detail=info)


FULL_RESTORE_STAGES = {**RESTORE_STAGES, 'manifest': 'сверка схемы и связей БД',
                       'files': 'восстановление файлов и проверка ключей'}
FULL_RESTORE_COUNTS = ('archive_files', 'file_refs', 'vault_checks', 'chat_keys',
                       'chat_unbacked', 'marketing_keys', 'chat_attachments')


def _full_report(directory, name, now):
    try:
        with (directory / name).open('rb') as stream:
            record = json.loads(stream.read(2048))
    except FileNotFoundError:
        return None
    if (not isinstance(record, dict) or set(record) != {'version', 'time', 'backup_time', 'bytes', 'stage', 'tables', *FULL_RESTORE_COUNTS}
            or type(record['version']) is not int or record['version'] != 1
            or type(record['time']) is not int or not 0 < record['time'] <= now + 60
            or type(record['backup_time']) is not int or not 0 <= record['backup_time'] <= record['time'] + 60
            or type(record['bytes']) is not int or not 0 <= record['bytes'] < 2**63
            or type(record['tables']) is not int or record['tables'] not in (0, 12)
            or record['stage'] not in (*FULL_RESTORE_STAGES, 'restored')
            or any(type(record[key]) is not int or not 0 <= record[key] <= 999_999_999 for key in FULL_RESTORE_COUNTS)
            or (record['stage'] == 'restored' and (not record['backup_time'] or not record['bytes'] or record['tables'] != 12))):
        raise ValueError('Invalid full recovery metadata')
    return record


def full_recovery_status():
    """Never infer full recovery or key validity from a DB-only report."""
    directory = Path(current_app.config['BACKUP_STATUS_DIR'])
    now = time.time()
    try:
        hours = int(current_app.config.get('RESTORE_MAX_AGE_HOURS', '192'))
        if not 1 <= hours <= 8760:
            raise ValueError
        last = _full_report(directory, 'full-restore-success.json', now)
        attempt = _full_report(directory, 'full-restore-attempt.json', now)
        if last and last['stage'] != 'restored':
            raise ValueError
    except (OSError, ValueError, TypeError):
        return dict(state='failed', level='danger', title='Повреждён отчёт полной проверки', detail='Проверьте журнал задания.')
    info = (f"Проверено: {_date(last)}. Архив от {_date({'time': last['backup_time']})}; "
            f"файлов: {last['archive_files']}, ссылок из БД: {last['file_refs']}, "
            f"записей хранилища: {last['vault_checks']}, серверных ключей чата: {last['chat_keys']}, "
            f"вложений чата: {last['chat_attachments']}, токенов публикаций: {last['marketing_keys']}."
            if last else 'Нет подтверждённого восстановления файлов и ключей из согласованного комплекта.')
    if attempt and attempt['stage'] != 'restored':
        return dict(state='failed', level='danger', title=f"Ошибка · {FULL_RESTORE_STAGES[attempt['stage']]} · {_date(attempt)}", detail=info)
    if not last or not attempt or last != attempt:
        return dict(state='unchecked', level='warning', title='Полная проверка не выполнялась', detail=info)
    if now - min(last['time'], last['backup_time']) > hours * 3600:
        return dict(state='stale', level='warning', title=f'Комплект или проверка старше {hours} ч', detail=info)
    if not last['vault_checks'] or not last['chat_keys'] or last['chat_unbacked']:
        return dict(state='unchecked', level='warning', title='БД и файлы восстановлены; ключи проверены не полностью',
                    detail=f"{info} У отдельных ключей нет шифрованных контрольных записей или есть клиентские ключи чата ({last['chat_unbacked']}).")
    return dict(state='ok', level='success', title='БД, файлы и ключи шифрования проверены',
                detail=info + ' SECRET_KEY проверен только на наличие; доступ через браузер и клиентские ключи проверяются отдельно.')
