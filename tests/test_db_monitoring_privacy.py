"""Metrics retain timings, but never SQL text, parameters or driver exception details."""
from flask import Flask

from templates.monitoring import db_monitoring as metrics


def test_sql_monitoring_projects_only_safe_fields_and_current_database(monkeypatch):
    queries = []
    def fetch(query, params=None):
        queries.append(query)
        if 'pg_extension' in query:
            return [{'installed': True}]
        return []
    monkeypatch.setattr(metrics, '_fetchall', fetch)
    assert metrics.get_active_queries() == []
    assert metrics.get_slow_queries() == {'installed': True, 'queries': []}
    active, _extension, slow = queries
    assert 'LEFT(query' not in active and 'LEFT(query' not in slow
    assert 'wait_event_type' in active and 'LIMIT 100' in active
    assert 'queryid::text' in slow and 'dbid = (SELECT oid FROM pg_database WHERE datname=current_database())' in slow


def test_database_monitoring_errors_are_sanitized(monkeypatch):
    app = Flask(__name__)
    class Session:
        def execute(self, *_args, **_kwargs):
            raise RuntimeError('synthetic-sensitive-value')
        def rollback(self):
            pass
    monkeypatch.setattr(metrics, 'db', type('FakeDatabase', (), {'session': Session()})())
    with app.app_context():
        assert metrics._fetchall('SELECT 1') == [{'error': 'Статистика недоступна'}]
        assert metrics.get_slow_queries() == {'installed': None, 'queries': [], 'unavailable': True}


def test_real_postgresql_active_query_never_returns_sql(app_and_db):
    from concurrent.futures import ThreadPoolExecutor
    from time import monotonic, sleep

    from sqlalchemy import text

    _app, _session = app_and_db
    engine = metrics.db.engine
    with engine.connect() as sleeper:
        pid = sleeper.execute(text('SELECT pg_backend_pid()')).scalar_one()
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(sleeper.execute, text("SELECT pg_sleep(1.5) /* synthetic-private-marker */"))
            limit = monotonic() + 1.4
            rows = []
            while monotonic() < limit and not future.done():
                rows = metrics.get_active_queries()
                metrics.db.session.rollback()  # Refresh the statistics snapshot.
                if any(row.get('pid') == pid for row in rows):
                    break
                sleep(.025)
            future.result(timeout=3)
    visible = next(row for row in rows if row.get('pid') == pid)
    assert 'query' not in visible
    assert 'synthetic-private-marker' not in str(visible)
    assert 'wait_type' in visible
