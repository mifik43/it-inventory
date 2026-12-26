"""Actual Guacamole 1.6 web UI regression (disposable gateway only).

No production credentials or network targets. Starts a synthetic empty JSON
session, then opens a direct client link in the same browser storage context.
The browser must authenticate freshly, reach the exact client route and attempt
the tunnel for the new JSON connection instead of reusing the empty context.
"""
import os
import sys
import time
from pathlib import Path
from urllib.parse import parse_qs, urlencode, urlsplit

from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault('KKM_POLLER_ENABLED', 'false')
from templates.devices.devices import encrypt_guacamole_payload, guacamole_client_url


def main():
    gateway = os.environ.get('GUAC_TEST_URL', 'http://127.0.0.1:58080/guacamole/').rstrip('/') + '/'
    parts = urlsplit(gateway)
    assert parts.hostname == '127.0.0.1' and parts.scheme in ('http', 'https')
    key = '0123456789abcdef0123456789abcdef'  # disposable fixture only
    def encrypt(connections):
        return encrypt_guacamole_payload({
            'username': 'fixture-direct-browser', 'expires': int((time.time() + 60) * 1000),
            'connections': connections,
        }, key)

    def is_token_response(response):
        return urlsplit(response.url).path.endswith('/api/tokens') and response.request.method == 'POST'

    with sync_playwright() as pw:
        launch_args = {'headless': True, 'args': ['--no-sandbox']}
        if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
            launch_args['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
        browser = pw.chromium.launch(**launch_args)
        # TLS is self-signed in the disposable CI stack only.
        context = browser.new_context(ignore_https_errors=True, service_workers='block', viewport={'width': 1000, 'height': 750})
        page = context.new_page()
        # Prevent any unexpected navigation or browser connection outside the fixture.
        context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(gateway) else route.abort())
        home = gateway + '#/?' + urlencode({'data': encrypt({}), 'token': ''})
        with page.expect_response(is_token_response, timeout=30000) as token_info:
            page.goto(home, wait_until='domcontentloaded')
        old_response = token_info.value
        assert old_response.status == 200, 'Initial JSON auth failed'
        old_token = old_response.json()['authToken']
        # Wait until the old session actually became usable in the UI/storage.
        page.get_by_text('fixture-direct-browser', exact=True).first.wait_for(timeout=15000)

        attempts = []
        page.on('websocket', lambda ws: attempts.append(ws.url))
        page.on('request', lambda req: attempts.append(req.url) if '/tunnel?' in req.url else None)
        name = 'IT-000123 SSH #456'
        payload = encrypt({
            name: {'protocol': 'ssh', 'parameters': {
                'hostname': 'it-fixture-ssh', 'port': '2222', 'username': 'fixture', 'password': 'fixture-only',
            }},
        })
        direct = guacamole_client_url(gateway, name, payload)
        with page.expect_response(is_token_response, timeout=30000) as token_info:
            page.goto(direct, wait_until='domcontentloaded')
        fresh_response = token_info.value
        assert fresh_response.status == 200, 'Fresh JSON auth failed'
        submitted = parse_qs(fresh_response.request.post_data or '', keep_blank_values=True)
        assert submitted.get('token') == [''], 'Browser reused a stale token'
        fresh = fresh_response.json()
        fresh_token = fresh['authToken']
        assert old_token != fresh_token and fresh['dataSource'] == 'json', 'Browser did not establish a fresh JSON session'
        directory = context.request.get(gateway + 'api/session/data/json/connections',
                                        headers={'Guacamole-Token': fresh_token}, timeout=10000)
        assert directory.status == 200 and set(directory.json()) == {name}, 'JSON directory does not contain the new profile'

        def expected_tunnel(url):
            query = parse_qs(urlsplit(url).query)
            return (query.get('GUAC_ID') == [name] and query.get('GUAC_TYPE') == ['c']
                    and query.get('GUAC_DATA_SOURCE') == ['json'])
        for _ in range(150):
            if any(expected_tunnel(url) for url in attempts):
                break
            page.wait_for_timeout(200)
        assert any(expected_tunnel(url) for url in attempts), 'Guacamole did not open the exact selected client'
        if os.getenv('GUAC_TEST_EXPECT_SHELL') == '1':
            # Allow the disposable actual guacd/SSH fixture to complete its
            # handshake. CI verifies the server-side shell-open marker.
            page.wait_for_timeout(8000)
        print('PASS: real Guacamole UI replaced stale JSON token and requested the selected SSH tunnel.')
        browser.close()


if __name__ == '__main__':
    main()
