"""Bounded real-HTTP load smoke for a NEW, empty, local PostgreSQL database.

Never point this script at a running deployment. It populates only synthetic data.
"""
import argparse
import json
import math
import os
import statistics
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Thread
from time import perf_counter

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

ROUTES = {
    'health': '/healthz',
    'dashboard': '/',
    'devices': '/devices?q=LoadFixture',
    'providers': '/providers',
    'helpdesk': '/helpdesk/',
    'documents': '/documents/?q=LoadFixture',
    'sites': '/sites/?q=LoadFixture',
    'search': '/search/?q=LoadFixture',
}


def bounded_int(low, high):
    def parse(value):
        try:
            number = int(value)
        except ValueError as exc:
            raise argparse.ArgumentTypeError('expected an integer') from exc
        if not low <= number <= high:
            raise argparse.ArgumentTypeError(f'expected {low}–{high}')
        return number
    return parse


def percentile(values, proportion):
    return sorted(values)[math.ceil(len(values) * proportion) - 1]


def fixture_database(scale):
    from models import (
        Device,
        Document,
        Organization,
        Provider,
        Site,
        SoftwareCube,
        Ticket,
        User,
        db,
    )
    now = datetime.now(UTC).replace(tzinfo=None)
    orgs = [Organization(name=f'LoadFixture office {i:02}') for i in range(10)]
    db.session.add_all(orgs)
    db.session.flush()
    user_id = User.query.filter_by(username='admin').one().id
    db.session.add_all(Site(name=f'LoadFixture site {i:04}', organization_id=orgs[i % 10].id,
                            city='Synthetic') for i in range(max(20, scale // 10)))
    db.session.add_all(Device(name=f'LoadFixture device {i:05}', type='PC', location='Synthetic',
                              organization_id=orgs[i % 10].id) for i in range(scale))
    db.session.add_all(Provider(name=f'LoadFixture ISP {i:04}', service_type='Internet',
                                object_location='Synthetic', city='Synthetic',
                                organization_id=orgs[i % 10].id) for i in range(max(20, scale // 10)))
    db.session.add_all(SoftwareCube(name=f'LoadFixture software {i:04}', software_type='Office',
                                    license_type='Team', object_location='Synthetic', price=10,
                                    organization_id=orgs[i % 10].id) for i in range(max(20, scale // 2)))
    db.session.add_all(Ticket(title=f'LoadFixture ticket {i:04}', description='Synthetic',
                              priority='normal', status='new', created_at=now,
                              updated_at=now, response_due_at=now + timedelta(hours=2),
                              resolution_due_at=now + timedelta(days=1), requester_id=user_id,
                              organization_id=orgs[i % 10].id) for i in range(max(20, scale // 2)))
    db.session.add_all(Document(title=f'LoadFixture document {i:04}', author_id=user_id,
                                organization_id=orgs[i % 10].id) for i in range(max(20, scale // 4)))
    db.session.commit()


def run(args, temp):
    import requests
    from sqlalchemy import create_engine, inspect
    from werkzeug.serving import WSGIRequestHandler, make_server

    # These are disposable credentials; no real service or network polling is used.
    os.environ.update({
        'SECRET_KEY': 'isolated-performance-test-only',
        'INITIAL_ADMIN_PASSWORD': 'isolated-load-password',
        'PASSWORD_VAULT_KEY': 'AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=',
        'CHAT_KEY_ENCRYPTION_KEY': 'AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE=',
        'KKM_POLLER_ENABLED': 'false', 'MONITOR_WATCHDOG': 'false',
        'KKM_DATA_DIR': str(Path(temp) / 'kkm'), 'LOG_DIR': str(Path(temp) / 'logs'),
        'SESSION_COOKIE_SECURE': 'false', 'GUACAMOLE_PUBLIC_URL': '',
        'GUACAMOLE_JSON_SECRET_KEY': '', 'PUBLIC_ORIGIN': 'http://127.0.0.1',
    })
    from config import config
    database = config.SQLALCHEMY_DATABASE_URI
    if (os.getenv('ALLOW_INVENTORY_LOAD_TEST') != '1' or database.host not in {'localhost', '127.0.0.1', '::1'}
            or database.database != 'inventory_load_test'):
        raise SystemExit('Refusing to run: use ALLOW_INVENTORY_LOAD_TEST=1 and a NEW local inventory_load_test DB.')
    engine = create_engine(database)
    try:
        # Refuse existing content rather than deleting it.
        with engine.connect() as conn:
            if inspect(conn).get_table_names(schema='public') or inspect(conn).get_view_names(schema='public'):
                raise SystemExit('Refusing to populate a database that is not empty.')
    finally:
        engine.dispose()

    from app import app
    from models import db

    app.instance_path = temp
    with app.app_context():
        fixture_database(args.scale)
        db.session.remove()

    class QuietHandler(WSGIRequestHandler):
        def log_request(self, *args, **kwargs):
            pass

    server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
    url = f'http://127.0.0.1:{server.server_port}'
    app.config['PUBLIC_ORIGIN'] = url
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with requests.Session() as session:
            session.trust_env = False
            login = session.post(url + '/users/login',
                                 data={'username': 'admin', 'password': os.environ['INITIAL_ADMIN_PASSWORD']},
                                 headers={'Origin': url}, timeout=15, allow_redirects=False)
            if login.status_code != 302 or login.headers.get('Location') != '/':
                raise RuntimeError(f'Synthetic login failed (HTTP {login.status_code})')
            cookies = session.cookies.copy()
            for name, path in ROUTES.items():
                response = session.get(url + path, timeout=15, allow_redirects=False)
                if (response.status_code != 200 or
                        (name == 'health' and response.json().get('status') != 'ok') or
                        (name in {'devices', 'providers', 'helpdesk', 'documents', 'sites', 'search'} and
                         'LoadFixture' not in response.text)):
                    raise RuntimeError(f'Warmup failed: {name} HTTP {response.status_code}')

        def worker(offset):
            timings = []
            with requests.Session() as session:
                session.trust_env = False
                session.cookies.update(cookies)
                routes = list(ROUTES.items())
                for iteration in range(args.rounds):
                    # Different starting endpoints for concurrent clients.
                    for index in range(len(routes)):
                        name, path = routes[(index + offset + iteration) % len(routes)]
                        start = perf_counter()
                        response = session.get(url + path, timeout=15, allow_redirects=False)
                        elapsed = perf_counter() - start
                        if response.status_code != 200:
                            raise RuntimeError(f'{name} HTTP {response.status_code}')
                        if name == 'health' and response.json().get('status') != 'ok':
                            raise RuntimeError('Database readiness failed under concurrent load')
                        timings.append((name, elapsed * 1000))
            return timings

        start = perf_counter()
        with ThreadPoolExecutor(max_workers=args.clients) as pool:
            measurements = [item for result in pool.map(worker, range(args.clients)) for item in result]
        wall = perf_counter() - start
        report = {'synthetic_devices': args.scale, 'clients': args.clients, 'rounds': args.rounds,
                  'total_requests': len(measurements), 'errors': 0, 'wall_seconds': round(wall, 2),
                  'requests_per_second': round(len(measurements) / wall, 2), 'routes': {}}
        for name in ROUTES:
            values = [ms for title, ms in measurements if title == name]
            report['routes'][name] = {'count': len(values), 'p50_ms': round(statistics.median(values), 1),
                                       'p95_ms': round(percentile(values, .95), 1),
                                       'max_ms': round(max(values), 1)}
        print(json.dumps(report, ensure_ascii=False, indent=2))
    finally:
        server.shutdown()
        thread.join(timeout=10)
        with app.app_context():
            db.session.remove()
            db.engine.dispose()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--scale', type=bounded_int(100, 5000), default=1000)
    parser.add_argument('--clients', type=bounded_int(1, 16), default=8)
    parser.add_argument('--rounds', type=bounded_int(1, 10), default=3)
    args = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='inventory-load-') as tmp:
        run(args, tmp)


if __name__ == '__main__':
    main()
