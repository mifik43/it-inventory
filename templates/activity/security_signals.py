"""Bounded, server-observed security counters without browser/request identifiers.

Only three fixed kinds, UTC five-minute windows, at most 1000 counts/window.
They describe rejected requests, never identify an attacker or prove compromise.
"""
from datetime import UTC, datetime, timedelta
from threading import Lock
from time import monotonic

from flask import current_app
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError

from models import SecuritySignal, db

WINDOW_MINUTES = 5
RETENTION = timedelta(days=7)
MAX_COUNT = 1000
_LOCK = Lock()
# Thresholds are deliberately for notification, not additional blocking.
KINDS = {
    'login_failed': ('Неудачные попытки входа', 5),
    'auth_throttled': ('Отклонено по лимиту попыток', 1),
    'origin_rejected': ('Отклонён адрес источника запроса', 5),
}


def current_window(at=None):
    at = datetime.now(UTC).replace(tzinfo=None) if at is None else at
    return at.replace(minute=at.minute - at.minute % WINDOW_MINUTES, second=0, microsecond=0)


def record_signal(kind):
    """Keep a failed security request failed even if the optional counter fails.

    Call only before mutations or after the caller has ended its own transaction.
    A separate transaction persists even when the rejected HTTP request aborts.
    """
    if kind not in KINDS:
        raise ValueError('Unknown security signal')
    if current_app.extensions.get('sqlalchemy') is not db:
        # The origin guard also supports minimal apps without a database.
        return
    table = SecuritySignal.__table__
    window = current_window()
    # One fixed-size in-memory cache per worker/app. Once the global row has
    # saturated, skip further writes for that kind; never create client buckets.
    # Pruning is attempted once per worker/window, not on every rejection.
    with _LOCK:
        state = current_app.extensions.get('security_signal_state')
        if state is None or state['window'] != window:
            state = {'window': window, 'saturated': set(), 'pruned': False, 'retry_after': 0.0}
            current_app.extensions['security_signal_state'] = state
        if kind in state['saturated'] or monotonic() < state['retry_after']:
            return
        prune = not state['pruned']
        state['pruned'] = True
    try:
        with db.engine.begin() as connection:
            # Timestamp-first primary key bounds cleanup and period searches.
            if prune:
                connection.execute(table.delete().where(table.c.window_start < window - RETENTION))
            insert = pg_insert if connection.dialect.name == 'postgresql' else sqlite_insert
            stmt = insert(table).values(window_start=window, kind=kind, count=1)
            result = connection.execute(stmt.on_conflict_do_update(
                index_elements=[table.c.window_start, table.c.kind],
                set_={'count': table.c.count + 1}, where=table.c.count < MAX_COUNT,
            ))
        if not result.rowcount:
            with _LOCK:
                state['saturated'].add(kind)
    except SQLAlchemyError:
        # Back off globally per worker if the optional counter cannot write.
        # Never log request data, SQL bind values, or render the exception.
        with _LOCK:
            state['retry_after'] = monotonic() + 5.0
        current_app.logger.warning('Security signal counter unavailable')
