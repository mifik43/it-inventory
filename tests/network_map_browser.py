"""Exercise the local topology UI in Chromium against synthetic saved nodes only."""
import os
import sys
import tempfile
from pathlib import Path
from threading import Thread

from playwright.sync_api import expect, sync_playwright
from werkzeug.serving import WSGIRequestHandler, make_server

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.environ['KKM_POLLER_ENABLED'] = 'false'
from templates.roles.permissions import Permissions as P
from tests.test_network_map import build_map_app


class QuietHandler(WSGIRequestHandler):
    def log_request(self, *args, **kwargs):
        pass


def run_browser(database_uri):
    app, rights = build_map_app(database_uri)
    server = make_server('127.0.0.1', 0, app, threaded=True, request_handler=QuietHandler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f'http://127.0.0.1:{server.server_port}'
    try:
        with sync_playwright() as pw:
            args = {'headless': True, 'args': ['--no-sandbox']}
            if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                args['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
            browser = pw.chromium.launch(**args)
            context = browser.new_context(viewport={'width': 1300, 'height': 850})
            context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(base + '/') else route.abort())
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(base + '/network_graph/1')
            expect(page.locator('.map-node')).to_have_count(4)
            expect(page.locator('.map-edge')).to_have_count(1)
            expect(page.locator('.map-node.status-down')).to_have_count(1)
            page.locator('#map-legacy').check()
            expect(page.locator('.map-edge.is-legacy')).to_have_count(1)
            page.locator('#map-legacy').uncheck()
            page.locator('#map-search').fill('Printer')
            expect(page.locator('.map-node')).to_have_count(1)
            expect(page.locator('.map-edge')).to_have_count(0)
            page.locator('#map-clear').click()
            page.locator('#map-status').select_option('down')
            expect(page.locator('.map-node')).to_have_count(1)
            page.locator('#map-clear').click()
            page.locator('[data-node-id="1"]').click()
            expect(page.locator('#node-inventory-link')).to_have_attribute('href', '/devices/101/card')
            page.locator('#node-inventory-link').click()
            expect(page.get_by_role('heading', name='Паспорт устройства')).to_be_visible()
            page.go_back()
            page.locator('[data-node-id="3"]').click()
            page.locator('#map-editor summary').click()
            page.locator('#inventory-search-button').click()
            expect(page.locator('#edit-inventory option[value="103"]')).to_have_count(1)
            page.locator('#edit-inventory').select_option('103')
            page.locator('#edit-confirm').check()
            page.locator('#map-edit-form button[type=submit]').click()
            expect(page.locator('[data-node-id="3"].status-up')).to_have_count(1)
            expect(page.locator('.map-edge')).to_have_count(2)
            page.set_viewport_size({'width': 390, 'height': 844})
            page.locator('#map-fit').click()
            expect(page.locator('[data-node-id="3"]')).to_be_visible()
            rights[:] = [P.network_graph_read]
            page.reload()
            expect(page.locator('#map-edit-form')).to_have_count(0)
            expect(page.locator('.map-node.status-restricted')).to_have_count(4)
            assert not errors, errors
            browser.close()
            print('PASS: saved edges, legacy toggle, status/search filters, unified card, explicit inventory binding, editor confirmation, mobile and reader permissions.')
    finally:
        server.shutdown()
        thread.join(timeout=3)
        from models import db
        with app.app_context():
            db.session.remove()
            db.engine.dispose()


def main():
    # Browser requests run concurrently. SQLite in-memory uses one StaticPool
    # connection for all threads, causing intermittent cursor/API misuse.
    # A disposable file allows separate connections without sharing a cursor.
    with tempfile.TemporaryDirectory(prefix='network-map-browser-') as tmp:
        run_browser('sqlite:///' + str(Path(tmp) / 'map.db'))


if __name__ == '__main__':
    main()
