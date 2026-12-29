"""Independent recurring-task scheduler; does not import the web app."""
import argparse
import sys
import time


def main():
    parser = argparse.ArgumentParser(description='Плановые повторяющиеся задачи (даты UTC)')
    parser.add_argument('--apply', action='store_true', help='Разрешить запись задач и эскалаций в БД')
    parser.add_argument('--watch', action='store_true', help='Проверять расписания непрерывно (требуется --apply)')
    parser.add_argument('--interval', type=int, default=60, help='Период опроса, секунд (15–3600)')
    args = parser.parse_args()
    if args.watch and not args.apply:
        parser.error('--watch требует явного --apply')
    if not 15 <= args.interval <= 3600:
        parser.error('--interval должен быть 15–3600 секунд')

    from flask import Flask
    from sqlalchemy import inspect

    from config import get_connection_string
    from models import Todo, db
    from templates.base.module_registry import is_module_enabled
    from templates.recurring_tasks.models import RecurringTaskOccurrence as Occurrence
    from templates.recurring_tasks.models import RecurringTaskTemplate as Template
    from templates.recurring_tasks.service import run_once, utcnow

    # No app.py import, migrations, initial admin, KKM/watchdog, Socket.IO,
    # requests to other services, or background publication processing.
    app = Flask('recurring-tasks-worker')
    app.config.update(SQLALCHEMY_DATABASE_URI=get_connection_string(),
                      SQLALCHEMY_TRACK_MODIFICATIONS=False,
                      SQLALCHEMY_ENGINE_OPTIONS={'pool_pre_ping': True})
    db.init_app(app)
    with app.app_context():
        if db.engine.dialect.name != 'postgresql':
            parser.error('Рабочий процесс требует PostgreSQL')
        if not {'recurring_task_templates', 'recurring_task_occurrences'}.issubset(inspect(db.engine).get_table_names()):
            parser.error('Сначала примените миграции приложения')
        if not args.apply:
            if not (is_module_enabled('todo') and is_module_enabled('recurring_tasks')):
                print('Модуль отключён. Без записи.')
                return 0
            today = utcnow().date()
            due = Template.query.filter(Template.enabled.is_(True), Template.next_run <= today).count()
            overdue = Occurrence.query.join(Todo, Todo.id == Occurrence.todo_id).filter(
                Occurrence.escalation_enabled.is_(True), Occurrence.escalated_at.is_(None),
                Todo.organization_id == Occurrence.organization_id, Todo.is_completed.is_not(True),
                Todo.status != 'выполнена', Todo.due_date < today).count()
            print(f'Проверка без изменений: расписаний к обработке {due}, просрочек для эскалации {overdue}.')
            return 0
    while True:
        try:
            with app.app_context():
                result = run_once()
                print(f'Создано: {result.created}; эскалировано: {result.escalated}; '
                      f'дубликаты: {result.skipped_existing}; блокировки: {result.blocked}; '
                      f'модуль отключён: {result.disabled}; другой процесс активен: {result.busy}.', flush=True)
        except Exception:  # noqa: BLE001 - worker boundary must not expose raw DB errors
            # Do not log DSNs, task titles, or sensitive database values.
            print('Обработка не завершена. Проверьте конфигурацию и миграции БД.', file=sys.stderr, flush=True)
            if not args.watch:
                return 1
        if not args.watch:
            return 0
        time.sleep(args.interval)


def start_background_scheduler(app):
    """Existing single-process deployment: bounded DB work, never an HTTP request.

    PostgreSQL transaction locking also permits a separate worker/replica
    without duplicate tasks. No external actions or network probes.
    """
    import threading
    from models import db
    from templates.recurring_tasks.service import run_once

    if not app.config.get('RECURRING_TASKS_BACKGROUND', False) or app.config.get('TESTING'):
        return None
    if 'recurring_scheduler' in app.extensions:
        return app.extensions['recurring_scheduler']
    with app.app_context():
        if db.engine.dialect.name != 'postgresql':
            return None

    stop = threading.Event()

    def loop():
        while not stop.wait(60):
            try:
                with app.app_context():
                    result = run_once()
                    if result.created or result.escalated:
                        app.logger.info('Recurring tasks: created=%d escalated=%d', result.created, result.escalated)
            except Exception:
                # Never put raw SQL, DSN or task text in production logs.
                app.logger.warning('Recurring task processing failed; will retry.')

    thread = threading.Thread(target=loop, name='recurring-tasks-watchdog', daemon=True)
    state = (thread, stop)
    app.extensions['recurring_scheduler'] = state
    thread.start()
    return state


if __name__ == '__main__':
    sys.exit(main())
