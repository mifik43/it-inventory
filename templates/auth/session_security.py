import hmac
from urllib.parse import urlsplit

from flask import abort, current_app, redirect, request, session


def credential_stamp(user):
    # Cookies are signed, not encrypted: never put the stored password hash in one.
    message = f'credential:{user.id}:{user.password_hash}'.encode()
    return hmac.digest(current_app.secret_key.encode(), message, 'sha256').hex()


def enforce_browser_security():
    configured = (current_app.config.get('PUBLIC_ORIGIN') or '').rstrip('/')
    if configured and request.method == 'GET' and request.endpoint == 'users.login':
        # Normalize loopback aliases before the browser accepts a password. Do not
        # redirect a remote employee to loopback on their own workstation.
        canonical = urlsplit(configured)
        incoming = urlsplit(request.host_url)
        loopback = {'localhost', '127.0.0.1', '::1'}
        if (incoming.hostname in loopback and canonical.hostname in loopback
                and incoming.hostname != canonical.hostname and incoming.scheme == canonical.scheme
                and incoming.port == canonical.port):
            return redirect(configured + request.path, 302)
    if request.method not in ('GET', 'HEAD', 'OPTIONS') and (
        session.get('user_id') or request.blueprint == 'users'
    ):
        origin = request.headers.get('Origin')
        if origin is None:
            try:
                ref = urlsplit(request.referrer or '')
                origin = f'{ref.scheme}://{ref.netloc}'
            except ValueError:
                abort(403)
        expected = configured or request.host_url
        # Only the direct Werkzeug launcher may add a LAN origin. Derive the
        # endpoint from the accepted socket, never from proxy headers or DNS.
        server_name = current_app.config.get('DIRECT_SERVER_NAME')
        conn = request.environ.get('werkzeug.socket')
        if (server_name and conn is not None and configured in ('', 'http://127.0.0.1:8000', 'http://localhost:8000')):
            ip, port = conn.getsockname()[:2]
            if ip != '127.0.0.1' and request.host_url.rstrip('/') in (
                    f'http://{ip}:{port}', f'http://{server_name}:{port}'):
                expected = request.host_url
        if origin != expected.rstrip('/'):
            abort(403, description='Адрес страницы не совпадает с разрешённым адресом сайта. '
                  'Пароль не проверялся. Откройте сайт по адресу, указанному в PUBLIC_ORIGIN, '
                  'или попросите администратора настроить адрес для вашей сети.')
    if session.get('user_id') and request.endpoint != 'static':
        from templates.base.requirements import get_current_user
        get_current_user()  # Clears revoked sessions even for legacy routes.