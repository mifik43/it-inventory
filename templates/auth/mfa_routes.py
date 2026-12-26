"""Private MFA enrollment, verification and recovery endpoints."""
from base64 import b64encode
from io import BytesIO
from urllib.parse import quote, urlencode

import zxingcpp
from flask import (
    abort,
    flash,
    make_response,
    redirect,
    render_template,
    request,
    session,
    url_for,
)
from PIL import Image
from werkzeug.security import check_password_hash

from models import MfaChallenge, MfaCredential, MfaRecoveryCode, User, db
from templates.auth import mfa
from templates.auth.admin_scope import admin_csrf
from templates.auth.login_sessions import now, revoke_user_sessions
from templates.auth.session_security import browser_csrf_token
from templates.auth.throttle import reserve_attempt
from templates.base.requirements import get_current_user, login_required


def private(template, status=200, **values):
    response = make_response(render_template(template, csrf=browser_csrf_token(), **values), status)
    response.headers['Cache-Control'] = 'no-store'
    # Same-origin form POSTs need a real origin for browser_security. There
    # are no secret-bearing URLs or external assets; cross-site referrers remain blocked.
    response.headers['Referrer-Policy'] = 'same-origin'
    response.headers['Content-Security-Policy'] = (
        "default-src 'none'; style-src 'self'; img-src data:; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'"
    )
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


def limit(user, purpose='mfa'):
    retry = reserve_attempt(str(user.id), purpose=purpose)
    if retry:
        return ('Слишком много попыток. Повторите позднее.', 429, {'Retry-After': str(retry),
                                                                   'Cache-Control': 'no-store'})
    return None


def qr_data(username, secret):
    label = quote('IT Inventory:' + username, safe='')
    uri = 'otpauth://totp/' + label + '?' + urlencode({
        'secret': secret, 'issuer': 'IT Inventory', 'algorithm': 'SHA1', 'digits': 6, 'period': 30,
    })
    code = zxingcpp.create_barcode(uri, zxingcpp.BarcodeFormat.QRCode, ec_level='M')
    result = BytesIO()
    Image.fromarray(code.to_image(scale=6)).save(result, 'PNG')
    return 'data:image/png;base64,' + b64encode(result.getvalue()).decode('ascii')


def register_mfa_routes(blueprint, finish_login):
    @blueprint.route('/mfa-login', methods=['GET', 'POST'])
    def mfa_login():
        token = session.get('mfa_login')
        row = mfa.challenge_for(token, 'login')
        user = db.session.get(User, row.user_id) if row else None
        if not mfa.valid_challenge(row, user):
            session.pop('mfa_login', None)
            flash('Время подтверждения входа истекло. Войдите снова.', 'warning')
            return redirect(url_for('users.login'))
        if request.method == 'GET':
            return private('auth/mfa_login.html')
        admin_csrf()
        limited = limit(user)
        if limited:
            return limited
        user = mfa.lock_user(user.id)
        row = mfa.challenge_for(token, 'login', user_id=user.id if user else -1, locked=True)
        if not mfa.valid_challenge(row, user) or not mfa.credential_for(user.id):
            db.session.rollback()
            session.pop('mfa_login', None)
            return redirect(url_for('users.login'))
        if not mfa.consume_factor(user.id, request.form.get('mfa_code', '')):
            mfa.event(user, 'mfa_failed')
            mfa.fail_challenge(row)
            flash('Неверный или уже использованный код. Проверьте время на телефоне.', 'error')
            return private('auth/mfa_login.html', status=401)
        db.session.delete(row)
        mfa.event(user, 'mfa_verified')
        return finish_login(user, session.get('inventory_device'))

    @blueprint.get('/mfa')
    @login_required
    def mfa_manage():
        user = get_current_user()
        enabled = bool(mfa.credential_for(user.id))
        secret = None
        row = mfa.challenge_for(session.get('mfa_enroll'), 'enroll', user_id=user.id)
        if not enabled and mfa.valid_challenge(row, user):
            try:
                secret = mfa.decrypt_secret(user.id, row.secret_encrypted)
            except ValueError:
                flash('Не удалось прочитать секрет MFA. Проверьте ключ хранилища и начните заново.', 'error')
        count = MfaRecoveryCode.query.filter_by(user_id=user.id).count() if enabled else 0
        return private('auth/mfa_manage.html', enabled=enabled, secret=secret,
                       qr=qr_data(user.username, secret) if secret else None, remaining=count)

    @blueprint.post('/mfa/start')
    @login_required
    def mfa_start():
        admin_csrf()
        user = get_current_user()
        limited = limit(user, 'mfa_setup')
        if limited:
            return limited
        user = mfa.lock_current(user)
        if mfa.credential_for(user.id):
            abort(409)
        if not check_password_hash(user.password_hash, request.form.get('current_password', '')):
            flash('Неверный текущий пароль.', 'error')
            return redirect(url_for('users.mfa_manage'))
        try:
            encrypted = mfa.encrypt_secret(user.id, mfa.new_secret())
        except ValueError:
            flash('Для подключения MFA администратору нужно настроить постоянный PASSWORD_VAULT_KEY.', 'error')
            return redirect(url_for('users.mfa_manage'))
        MfaChallenge.query.filter_by(user_id=user.id, purpose='enroll').delete(synchronize_session=False)
        token = mfa.create_challenge(user, 'enroll', encrypted)
        db.session.commit()
        session['mfa_enroll'] = token
        return redirect(url_for('users.mfa_manage'))

    @blueprint.post('/mfa/confirm')
    @login_required
    def mfa_confirm():
        admin_csrf()
        user = get_current_user()
        limited = limit(user, 'mfa_setup')
        if limited:
            return limited
        user = mfa.lock_current(user)
        if mfa.credential_for(user.id):
            abort(409)
        row = mfa.challenge_for(session.get('mfa_enroll'), 'enroll', user_id=user.id, locked=True)
        if not mfa.valid_challenge(row, user):
            session.pop('mfa_enroll', None)
            flash('Время настройки истекло. Начните заново.', 'warning')
            return redirect(url_for('users.mfa_manage'))
        try:
            secret = mfa.decrypt_secret(user.id, row.secret_encrypted)
        except ValueError:
            abort(503, 'Секрет настройки MFA недоступен.')
        counter = mfa.matching_counter(secret, request.form.get('mfa_code', '').strip())
        if counter is None:
            mfa.fail_challenge(row)
            flash('Неверный код приложения-аутентификатора.', 'error')
            return redirect(url_for('users.mfa_manage'))
        db.session.add(MfaCredential(user_id=user.id, secret_encrypted=row.secret_encrypted,
                                     last_counter=counter, enabled_at=now()))
        db.session.flush()
        codes = mfa.replace_recovery_codes(user.id)
        mfa.clear_challenges(user.id)
        revoke_user_sessions(user.id)
        mfa.event(user, 'mfa_enabled')
        db.session.commit()
        session.clear()
        return private('auth/mfa_recovery.html', codes=codes)

    def verify_change():
        admin_csrf()
        user = get_current_user()
        limited = limit(user, 'mfa_setup')
        if limited:
            return None, limited
        user = mfa.lock_current(user)
        if not mfa.credential_for(user.id):
            abort(409)
        password = request.form.get('current_password', '')
        code = request.form.get('mfa_code', '')
        if not check_password_hash(user.password_hash, password) or not mfa.consume_factor(user.id, code):
            mfa.event(user, 'mfa_failed')
            db.session.commit()
            flash('Неверный пароль или код MFA.', 'error')
            return None, redirect(url_for('users.mfa_manage'))
        return user, None

    @blueprint.post('/mfa/disable')
    @login_required
    def mfa_disable():
        user, error = verify_change()
        if error is not None:
            return error
        MfaRecoveryCode.query.filter_by(user_id=user.id).delete(synchronize_session=False)
        MfaCredential.query.filter_by(user_id=user.id).delete(synchronize_session=False)
        mfa.clear_challenges(user.id)
        revoke_user_sessions(user.id)
        mfa.event(user, 'mfa_disabled')
        db.session.commit()
        session.clear()
        flash('Двухфакторная аутентификация отключена. Войдите заново.', 'warning')
        return redirect(url_for('users.login'))

    @blueprint.post('/mfa/recovery')
    @login_required
    def mfa_regenerate():
        user, error = verify_change()
        if error is not None:
            return error
        codes = mfa.replace_recovery_codes(user.id)
        mfa.clear_challenges(user.id)
        revoke_user_sessions(user.id)
        mfa.event(user, 'mfa_recovery_replaced')
        db.session.commit()
        session.clear()
        return private('auth/mfa_recovery.html', codes=codes)
