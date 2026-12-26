"""Synthetic HTTPS browser check: no external gateway or equipment is used."""
from pathlib import Path
import os
import sys
from threading import Thread

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from flask import Flask, g, request, redirect  # noqa: E402
from jinja2 import ChoiceLoader, DictLoader  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402
from werkzeug.serving import make_server  # noqa: E402
from templates.monitoring import monitoring  # noqa: E402
from templates.roles.permissions import Permissions as P  # noqa: E402


def main():
    root = Path(__file__).resolve().parents[1]
    app = Flask('system-health-browser', root_path=str(root))
    app.config['SECRET_KEY'] = 'synthetic-only'
    app.jinja_loader = ChoiceLoader([DictLoader({'base/base.html': '{% block content %}{% endblock %}{% block scripts %}{% endblock %}'}), app.jinja_loader])
    app.register_blueprint(monitoring.bluprint_monitoring_routes)
    fixture = {'gateway_response': 503, 'gateway_check': True, 'allow': True, 'requests': [], 'redirects': 0}

    @app.before_request
    def rights():
        g._cached_permissions = [P.roles_manage, P.organizations_manage_all] if fixture['allow'] else []

    def snapshot():
        return {'services': [dict(name=name, state='unchecked', level='secondary', title='Не проверено', detail='Synthetic only')
                             for name in ('DB', 'Watchdog', 'Registry', 'Poller', 'Guacamole', 'Backup', 'Restore', 'App storage', 'Uploads', 'Backup disk', 'DB volume')],
                'warning_count': 0, 'gateway_check': fixture['gateway_check'], 'checked_at': 'Fixture'}

    monitoring.health_snapshot = snapshot

    @app.get('/guacamole/')
    def gateway():
        fixture['requests'].append((request.headers.get('Cookie'), request.query_string, request.headers.get('Referer')))
        if fixture['gateway_response'] == 302:
            return redirect('/should-not-be-requested')
        return '<h1>Fixture gateway</h1>', fixture['gateway_response']

    @app.get('/should-not-be-requested')
    def redirect_target():
        fixture['redirects'] += 1
        return 'Unexpected redirect follow'

    server = make_server('127.0.0.1', 0, app, ssl_context='adhoc', threaded=True)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        origin = f'https://127.0.0.1:{server.server_port}'
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(executable_path=os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE') or None,
                                                  args=['--no-sandbox'])
            context = browser.new_context(ignore_https_errors=True)
            context.add_cookies([dict(name='fixture-private-cookie', value='secret-fixture-not-a-real-secret', url=origin)])
            page = context.new_page()
            page.goto(origin + '/monitoring/health')
            gateway_card = page.locator('[data-health-card="4"]')
            gateway_card.get_by_text('HTTP 503').wait_for()
            page.get_by_text('Предупреждений: 1', exact=False).wait_for()
            assert fixture['requests'] == [(None, b'', None)]
            fixture['gateway_response'] = 200
            page.get_by_role('button', name='Обновить').click()
            gateway_card.get_by_text('HTTP 200 · отвечает').wait_for()
            page.get_by_text('Нет зарегистрированных предупреждений', exact=False).wait_for()
            fixture['gateway_response'] = 302
            page.get_by_role('button', name='Обновить').click()
            gateway_card.get_by_text('Нет доступного HTTP-ответа').wait_for()
            assert fixture['redirects'] == 0
            fixture['gateway_check'] = False
            page.get_by_role('button', name='Обновить').click()
            gateway_card.get_by_text('Не проверено').wait_for()
            assert len(fixture['requests']) == 3
            fixture['allow'] = False
            page.get_by_role('button', name='Обновить').click()
            page.get_by_text('Доступ к мониторингу прекращён.').wait_for()
            assert page.get_by_role('button', name='Обновить').is_disabled()
            assert len(fixture['requests']) == 3
            context.close()
            browser.close()
        print('PASS: protected synthetic browser health view, warnings, no-cookie HTTP probe, no redirects and revocation.')
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=3)


if __name__ == '__main__':
    main()
