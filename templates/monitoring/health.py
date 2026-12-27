"""Read-only operational checks. Never probe arbitrary network destinations.

The only actual network check beyond the configured SQLAlchemy database is the
same-origin Guacamole HTTP page check made by the operator's browser.
"""
from contextlib import suppress
from datetime import datetime, timezone
import os
import time
from urllib.parse import urlsplit

from flask import current_app
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from templates.base.database_helper import db
from templates.base.module_registry import is_module_enabled
from templates.devices.remote import gateway_settings
from templates.monitoring.backups import backup_status, full_recovery_status, restore_status
from templates.monitoring.storage import application_storage, host_storage
from templates.monitoring.health_state import availability_worker, kkm_worker, status


def database_role_flags():
    """Inspect only the current PostgreSQL role's declared capabilities."""
    if db.engine.dialect.name != 'postgresql':
        return None
    with db.engine.connect() as conn:
        return dict(conn.execute(text(
            'SELECT rolsuper, rolcreaterole, rolcreatedb, rolreplication, rolbypassrls '
            'FROM pg_roles WHERE rolname = current_user'
        )).mappings().one())


def database_health():
    start = time.monotonic()
    try:
        if db.session.execute(text('SELECT 1')).scalar_one() != 1:
            raise SQLAlchemyError()
    except SQLAlchemyError:
        with suppress(SQLAlchemyError):
            db.session.rollback()
        return status('База данных', 'failed', 'danger', 'Нет ответа БД', 'Проверка SELECT 1 не прошла. Подробности смотрите в закрытых логах сервера.')
    elapsed = round((time.monotonic() - start) * 1000)
    try:
        flags = database_role_flags()
    except SQLAlchemyError:
        return status('База данных', 'ok', 'warning', 'База отвечает; права не проверены',
                      f'Проверка SELECT 1: {elapsed} мс. Не удалось получить сведения о роли PostgreSQL.')
    if flags and any(flags.values()):
        privileges = ', '.join(label for key, label in (
            ('rolsuper', 'SUPERUSER'), ('rolcreaterole', 'CREATEROLE'), ('rolcreatedb', 'CREATEDB'),
            ('rolreplication', 'REPLICATION'), ('rolbypassrls', 'BYPASSRLS'),
        ) if flags.get(key))
        return status('База данных', 'ok', 'warning', 'Избыточные права роли PostgreSQL',
                      f'База отвечает. Обнаружены права: {privileges}. Планируйте переход на отдельную ограниченную роль; не меняйте рабочие права без проверки миграций.')
    return status('База данных', 'ok', 'success', 'База отвечает', f'Проверка SELECT 1: {elapsed} мс.')


def guacamole_health(devices_enabled):
    name = 'Guacamole'
    if not devices_enabled:
        return status(name, 'disabled', 'secondary', 'Модуль устройств отключён', 'Удалённый доступ не проверяется.'), False
    if not any(current_app.config.get(key) for key in ('GUACAMOLE_PUBLIC_URL', 'GUACAMOLE_JSON_SECRET_KEY')):
        return status(name, 'disabled', 'secondary', 'Не настроен', 'Укажите HTTPS-адрес и ключ JSON-аутентификации для удалённого доступа.'), False
    try:
        url, _ = gateway_settings()
        gateway = urlsplit(url)
        origin = urlsplit(current_app.config.get('PUBLIC_ORIGIN') or '')
    except (ValueError, TypeError, AttributeError):
        return status(name, 'failed', 'danger', 'Некорректная конфигурация', 'Проверьте HTTPS-адрес и ключ JSON-аутентификации. Значения не отображаются.'), False
    # No URL/secret sent to the browser. Enable a fixed /guacamole/ path only
    # if configured as part of this exact site's origin. Never follow redirects.
    same_origin_path = (gateway.scheme == origin.scheme and gateway.netloc == origin.netloc
                        and gateway.path == '/guacamole/' and not origin.path.strip('/'))
    detail = ('HTTP-ответ шлюза проверяется браузером на этой странице. Это не проверка guacd, JSON-аутентификации или удалённого сеанса.'
              if same_origin_path else 'Конфигурация проверена; внешний адрес или нестандартный путь не опрашиваются автоматически.')
    return status(name, 'unchecked', 'secondary', 'Доступность не проверялась', detail), same_origin_path


def registry_health(kkm_enabled):
    name = 'Реестр ККМ'
    if not kkm_enabled:
        return status(name, 'disabled', 'secondary', 'Модуль ККМ отключён', 'Реестр не проверяется.')
    from templates.kkm import kkm_config
    report = getattr(kkm_config, 'registry_status', None)
    if report is None:  # Older code during a staged rollout: do not read secrets.
        return status(name, 'unchecked', 'warning', 'Нет отчёта о реестре', 'Хранилище не предоставляет сводный статус.')
    try:
        registry = report()
        count = registry['count']
        if type(count) is not int or count < 0 or registry['state'] not in ('ready', 'uninitialized'):
            raise ValueError()
    except (SQLAlchemyError, OSError, ValueError, TypeError, KeyError, RuntimeError):
        # The registry query uses a separate connection; never expose its exception.
        return status(name, 'failed', 'danger', 'Ошибка хранилища', 'Не удалось получить сводку реестра. Данные не изменены.')
    if registry['state'] == 'uninitialized':
        return status(name, 'unchecked', 'warning', 'Реестр не инициализирован', 'Проверьте перенос старого реестра; отсутствие записей не означает успешную миграцию.')
    if count == 0:
        return status(name, 'empty', 'warning', 'Реестр пуст', 'Нет объектов для опроса. Проверьте конфигурацию или резервную копию.')
    return status(name, 'ok', 'success', 'Реестр доступен', f'Объектов: {count}. Состояние оборудования этим не проверяется.')


def kkm_poller_health(kkm_enabled):
    name = 'Фоновый опрос ККМ'
    configured = os.environ.get('KKM_POLLER_ENABLED', '').lower() in ('1', 'true', 'yes')
    if not configured:
        return status(name, 'disabled', 'secondary', 'Фоновый опрос отключён', 'KKM_POLLER_ENABLED не включён. Статусы могут обновляться вручную.')
    if not kkm_enabled:
        return status(name, 'unchecked', 'warning', 'Модуль отключён, опрос настроен', 'Проверьте настройки процесса; выключение модуля не подтверждает остановку фонового потока.')
    from templates.kkm.kkm_service import GLOBAL_SETTINGS
    interval = GLOBAL_SETTINGS.get('poll_interval')
    if type(interval) is not int or interval < 0:
        return status(name, 'failed', 'danger', 'Некорректный интервал', 'Проверьте интервал опроса в настройках ККМ.')
    if interval == 0:
        return status(name, 'disabled', 'secondary', 'Опрос на паузе', 'Интервал установлен в 0.')
    return kkm_worker.status(name, enabled=True, expected_delay=max(120, interval * 2 + 60),
                             max_runtime=max(1800, interval * 3))


def health_snapshot():
    database = database_health()
    if database['state'] == 'ok':
        devices = is_module_enabled('devices')
        kkm = is_module_enabled('kkm')
        monitoring = is_module_enabled('monitoring')
        gateway, check_gateway = guacamole_health(devices)
        registry = registry_health(kkm)
        poller = kkm_poller_health(kkm)
        watchdog = availability_worker.status('Контроль доступности устройств',
                                              enabled=bool(current_app.config.get('MONITOR_WATCHDOG') and devices and monitoring),
                                              expected_delay=180, max_runtime=300)
    else:
        def unverified(name):
            return status(name, 'unchecked', 'secondary', 'Не проверено', 'Нет ответа базы данных; проверка конфигурации недоступна.')
        gateway, check_gateway = unverified('Guacamole'), False
        registry = unverified('Реестр ККМ')
        poller = unverified('Фоновый опрос ККМ')
        watchdog = unverified('Контроль доступности устройств')
    backup = backup_status()
    backup_card = status('Резервная копия PostgreSQL', backup['state'],
                         backup['level'], backup['title'], backup['detail'])
    restore = restore_status()
    restore_card = status('Пробное восстановление PostgreSQL', restore['state'], restore['level'], restore['title'], restore['detail'])
    recovery = full_recovery_status()
    recovery_card = status('Восстановление файлов и ключей', recovery['state'], recovery['level'],
                           recovery['title'], recovery['detail'])
    services = [database, watchdog, registry, poller, gateway, backup_card, restore_card, recovery_card,
                *application_storage(), *host_storage()]
    warning_count = sum(item['level'] in ('danger', 'warning') for item in services)
    return {'services': services, 'warning_count': warning_count,
            'gateway_check': check_gateway, 'checked_at': datetime.now(timezone.utc).strftime('%d.%m.%Y %H:%M:%S UTC')}
