"""Process-local, bounded heartbeat evidence from existing background jobs.

This never starts an equipment check, stores device details or reads credentials.
A worker's heartbeat is reset when the application process is restarted.
"""
from datetime import datetime, timezone
from threading import Lock
import time


class WorkerHealth:
    def __init__(self):
        self._lock = Lock()
        self.thread = None
        self.started = self.active = self.last = self.result = self.count = None

    def register(self, thread):
        with self._lock:
            self.thread = thread
            self.started = time.monotonic()
            self.active = self.last = self.result = self.count = None

    def begin(self):
        with self._lock:
            self.active = time.monotonic()

    def finish(self, success, *, count=None):
        with self._lock:
            self.active = None
            self.last = (time.monotonic(), time.time())
            self.result = bool(success)
            self.count = count if success else None

    def status(self, name, *, enabled, expected_delay, max_runtime):
        with self._lock:
            now = time.monotonic()
            if not enabled:
                return status(name, 'disabled', 'secondary', 'Отключён', 'Фоновый запуск не настроен или модуль отключён.')
            if self.thread is None:
                return status(name, 'unchecked', 'warning', 'Нет потока в этом процессе', 'Ожидается фоновый поток; другой процесс может выполнять опрос.')
            if not self.thread.is_alive():
                return status(name, 'failed', 'danger', 'Поток остановлен', 'Ожидаемый фоновый поток не работает в этом процессе.')
            if self.active is not None and now - self.active > max_runtime:
                return status(name, 'stale', 'warning', 'Опрос затянулся', 'Текущий цикл не завершён в ожидаемый срок.')
            if self.last:
                when = datetime.fromtimestamp(self.last[1], timezone.utc).strftime('%d.%m.%Y %H:%M:%S UTC')
                detail = f'Последний завершённый цикл: {when}.'
                if not self.result:
                    return status(name, 'failed', 'danger', 'Ошибка последнего цикла', detail)
                if self.active is None and now - self.last[0] > expected_delay:
                    return status(name, 'stale', 'warning', 'Нет свежего цикла', detail)
                if self.count is not None:
                    detail += f' Объектов в цикле: {self.count}.'
                if self.count == 0:
                    return status(name, 'empty', 'warning', 'Нет объектов для опроса', detail)
                return status(name, 'ok', 'success', 'Цикл завершён', detail)
            if self.active is None and self.started is not None and now - self.started > expected_delay:
                return status(name, 'stale', 'warning', 'Нет первого цикла', 'Поток запущен, но не завершил ни одной проверки.')
            return status(name, 'unchecked', 'secondary', 'Ожидается первый цикл', 'Нет подтверждённого результата.')


def status(name, state, level, title, detail):
    return {'name': name, 'state': state, 'level': level, 'title': title, 'detail': detail}


availability_worker = WorkerHealth()
kkm_worker = WorkerHealth()
