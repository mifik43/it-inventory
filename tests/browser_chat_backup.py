"""Verify manual backup, no implicit download, and repeat confirmation with synthetic keys."""
import base64
import json
import os
import sys
import tempfile
import threading
from pathlib import Path

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
from nacl.public import PrivateKey
from playwright.sync_api import sync_playwright
from werkzeug.serving import make_server

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from test_chat import chat_app, signed_in


def main():
    with tempfile.TemporaryDirectory(prefix='chat-backup-browser-') as tmp:
        os.environ['CHAT_TEST_DATABASE_URI'] = 'sqlite:///' + str(Path(tmp) / 'test.db')
        os.environ.pop('CHAT_TEST_PG_SOCKET', None)
        app, _ = chat_app()
        user = signed_in(app, 1)
        key = PrivateKey.generate()
        enc = lambda value: base64.b64encode(bytes(value)).decode()
        pub = enc(key.public_key)
        assert user.post('/chat/api/me/key', json={'public_key': pub, 'private_key': enc(key)}).status_code == 200
        server = make_server('127.0.0.1', 0, app, threaded=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        origin = f'http://127.0.0.1:{server.server_port}'
        password = 'browser-test-only-pass'
        try:
            with sync_playwright() as pw:
                args = dict(headless=True, args=['--no-sandbox', '--disable-dev-shm-usage'],
                            downloads_path=tmp)
                if os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'):
                    args['executable_path'] = os.environ['PLAYWRIGHT_CHROMIUM_EXECUTABLE']
                browser = pw.chromium.launch(**args)
                context = browser.new_context(accept_downloads=True)
                context.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin) else route.abort())
                context.add_cookies([{'name': 'session', 'value': user.get_cookie('session').value, 'url': origin}])
                page = context.new_page()
                dialogs, downloads = [], []

                def dialog_handler(dialog):
                    dialogs.append(dialog.type)
                    if dialog.type == 'prompt':
                        dialog.accept(password)
                    elif dialog.type == 'confirm':
                        dialog.dismiss()
                    else:
                        dialog.dismiss()

                page.on('dialog', dialog_handler)
                page.on('download', downloads.append)
                page.goto(origin + '/chat/')
                page.wait_for_function("document.querySelector('#sync-label').textContent.includes('Ключ готов')")
                page.locator('#backup').evaluate("e => e.closest('details').open=true")
                page.wait_for_timeout(300)
                assert not downloads and not dialogs
                # Scripted export must be ignored, even when the element is visible.
                page.evaluate("document.getElementById('backup').click()")
                page.wait_for_timeout(500)
                assert not downloads and not dialogs

                # Manual user gesture creates one password-encrypted portable file.
                with page.expect_download() as info:
                    page.locator('#backup').click()
                download = info.value
                assert download.suggested_filename == 'chat-key-1.json'
                packet = json.loads(download.path().read_text())
                assert set(packet) == {'v', 'salt', 'iv', 'data'} and packet['v'] == 1
                dec = base64.b64decode
                derived = PBKDF2HMAC(algorithm=hashes.SHA256(), length=32,
                                     salt=dec(packet['salt']), iterations=600000).derive(password.encode())
                restored = json.loads(AESGCM(derived).decrypt(dec(packet['iv']), dec(packet['data']), None))
                assert restored == {'pub': pub, 'priv': enc(key)}
                assert dialogs == ['prompt'] and len(downloads) == 1
                download.delete()

                # Repeated export requires a separate confirmation; cancellation
                # prevents even the password prompt or the creation of another file.
                page.locator('#backup').click()
                page.wait_for_timeout(500)
                assert dialogs == ['prompt', 'confirm'] and len(downloads) == 1
                page.reload()
                page.wait_for_function("document.querySelector('#sync-label').textContent.includes('Ключ готов')")
                page.locator('#backup').evaluate("e => e.closest('details').open=true")
                page.wait_for_timeout(400)
                assert len(downloads) == 1
                page.locator('#backup').click()
                page.wait_for_timeout(300)
                assert dialogs == ['prompt', 'confirm', 'confirm'] and len(downloads) == 1

                # The user may still intentionally export another copy.
                page.remove_listener('dialog', dialog_handler)

                def confirm_export(dialog):
                    if dialog.type == 'confirm':
                        dialog.accept()
                    elif dialog.type == 'prompt':
                        dialog.accept(password)
                    else:
                        dialog.dismiss()

                page.on('dialog', confirm_export)
                with page.expect_download() as second:
                    page.locator('#backup').click()
                second.value.delete()
                assert len(downloads) == 2

                # Fresh browser context uses server key recovery with no file download.
                separate = browser.new_context(accept_downloads=True)
                separate.route('**/*', lambda route: route.continue_() if route.request.url.startswith(origin) else route.abort())
                separate.add_cookies([{'name': 'session', 'value': user.get_cookie('session').value, 'url': origin}])
                recovered = separate.new_page()
                fresh_downloads = []
                recovered.on('download', fresh_downloads.append)
                recovered.goto(origin + '/chat/')
                recovered.wait_for_function("document.querySelector('#sync-label').textContent.includes('Ключ готов')")
                recovered.wait_for_timeout(400)
                assert not fresh_downloads
                separate.close()
                context.close()
                browser.close()
            print('PASS: no automatic or scripted key download, authenticated encrypted export, duplicate confirmation, fresh-device recovery')
        finally:
            server.shutdown()
            thread.join(timeout=5)


if __name__ == '__main__':
    main()
