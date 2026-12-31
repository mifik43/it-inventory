import hmac
import secrets
from urllib.parse import urlsplit

from flask import abort, current_app, redirect, request, session


def _origin_key(value):
    """Return a canonical (scheme, host, port) tuple for a browser origin."""
    try:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in ('http', 'https') or not parsed.hostname:
            return None
        if parsed.username is not None or parsed.password is not None:
            return None
        if parsed.path not in ('', '/') or parsed.query or parsed.fragment:
            return None
        scheme = parsed.scheme.lower()
        port = parsed.port or (443 if scheme == 'https' else 80)
        return scheme, parsed.hostname.rstrip('.').lower(), port
    except (TypeError, ValueError):
        return None


def credential_stamp(user):
    # Cookies are signed, not encrypted: never put the stored password hash in one.
    message = f'credential:{user.id}:{user.password_hash}'.encode()
    return hmac.digest(current_app.secret_key.encode(), message, 'sha256').hex()


def browser_csrf_token():
    token = session.get('browser_csrf_token')
    if not token:
        token = secrets.token_urlsafe(32)
        session['browser_csrf_token'] = token
    return token


def enforce_browser_security():
    # Bound account forms before the origin/CSRF logic parses request.form.
    # Avatar upload is the sole large account request and has its own file cap.
    if ((request.blueprint == 'users' or request.endpoint == 'dashboard_preferences')
            and request.method not in ('GET', 'HEAD', 'OPTIONS')):
        limit = (5 * 1024 * 1024 + 128 * 1024
                 if request.endpoint == 'users.upload_profile_avatar' else 32 * 1024)
        request.max_content_length = min(request.max_content_length or limit, limit)
        request.max_form_memory_size = min(request.max_form_memory_size or 256 * 1024, 256 * 1024)
        if request.content_length is not None and request.content_length > request.max_content_length:
            abort(413)
    if request.method == 'POST' and request.blueprint in {
            'changes', 'cmdb', 'recurring_tasks', 'employee_lifecycle', 'itsm_knowledge', 'itsm_problems'}:
        limit = {'cmdb': 16 * 1024, 'itsm_knowledge': 48 * 1024, 'itsm_problems': 48 * 1024}.get(request.blueprint, 64 * 1024)
        request.max_content_length = min(request.max_content_length or limit, limit)
        request.max_form_memory_size = min(request.max_form_memory_size or limit, limit)
        if request.content_length is not None and request.content_length > request.max_content_length:
            abort(413)
    if request.endpoint == 'developer_feedback.index' and request.method == 'POST':
        # Cap a regular URL-encoded feedback form before any CSRF form parsing.
        limit = 48 * 1024
        request.max_content_length = min(request.max_content_length or limit, limit)
        request.max_form_memory_size = min(request.max_form_memory_size or limit, limit)
        if request.content_length is not None and request.content_length > request.max_content_length:
            abort(413)
    if request.endpoint == 'helpdesk.service_manage' and request.method == 'POST':
        limit = 16 * 1024
        request.max_content_length = min(request.max_content_length or limit, limit)
        request.max_form_memory_size = min(request.max_form_memory_size or limit, limit)
        if request.content_length is not None and request.content_length > request.max_content_length:
            abort(413)
    if request.endpoint == 'todo.detail' and request.method == 'POST':
        # A comment is <=5000 characters; cap form bytes before parsing.
        limit = 64 * 1024
        request.max_content_length = min(request.max_content_length or limit, limit)
        request.max_form_memory_size = min(request.max_form_memory_size or limit, limit)
        if request.content_length is not None and request.content_length > request.max_content_length:
            abort(413)
    if request.endpoint in ('devices.bulk_preview', 'devices.bulk_apply'):
        limit = 16 * 1024
        request.max_content_length = min(request.max_content_length or limit, limit)
        request.max_form_memory_size = min(request.max_form_memory_size or limit, limit)
        if request.content_length is not None and request.content_length > request.max_content_length:
            abort(413)
    configured = (current_app.config.get('PUBLIC_ORIGIN') or '').rstrip('/')
    if _origin_key(configured) is not None and request.method == 'GET' and request.endpoint == 'users.login':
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
        # Some browsers send the literal "null" for form posts from a page
        # whose origin is opaque (for example, due to a restrictive referrer
        # policy). In that case, validate the Referer origin instead.
        if origin is None or origin == 'null':
            try:
                ref = urlsplit(request.referrer or '')
                origin = f'{ref.scheme}://{ref.netloc}' if ref.scheme and ref.netloc else None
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
        expected_key = _origin_key(expected)
        if expected_key is None:
            current_app.logger.error('Invalid PUBLIC_ORIGIN or request host; rejecting unsafe request')
            abort(403, description='Некорректный адрес сайта. Проверьте настройку PUBLIC_ORIGIN.')
        origin_matches = _origin_key(origin) == expected_key
        # A few browser/form configurations omit Origin and Referer entirely.
        # Permit that case only for a form carrying this session's CSRF token.
        # An explicit Origin (including "null") still has to match the site.
        origin_missing = request.headers.get('Origin') is None and not request.referrer
        csrf_valid = False
        # A known origin can be accepted or rejected before parsing the form.
        # Only the missing-origin compatibility path needs to inspect the token.
        if not origin_matches and origin_missing:
            csrf_expected = session.get('browser_csrf_token', '')
            if csrf_expected:
                csrf_supplied = request.form.get('csrf_token', '')
                csrf_valid = bool(csrf_supplied and csrf_supplied.isascii() and hmac.compare_digest(
                    csrf_expected, csrf_supplied
                ))
        if not origin_matches and not csrf_valid:
            # Origin/path/host are partly client-controlled. Avoid retaining them in
            # logs or the aggregate counter, including query-like data in a header.
            from templates.activity.security_signals import record_signal
            record_signal('origin_rejected')
            current_app.logger.warning('Rejected cross-origin request')
            abort(403, description='Адрес страницы не совпадает с разрешённым адресом сайта. '
                  'Пароль не проверялся. Откройте сайт по адресу, указанному в PUBLIC_ORIGIN, '
                  'или попросите администратора настроить адрес для вашей сети.')
    if session.get('user_id') and request.endpoint != 'static':
        from templates.base.requirements import get_current_user
        get_current_user()  # Clears revoked sessions even for legacy routes.
