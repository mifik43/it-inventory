from flask import Blueprint, render_template, request, redirect, url_for, flash, session, send_from_directory, abort, current_app
from secrets import token_hex
from pathlib import Path
from io import BytesIO
import os
from PIL import Image, UnidentifiedImageError
from werkzeug.security import check_password_hash
from templates.base.database_helper import db
from models import User, Role, UserRole, Organization
from templates.base.requirements import login_required, get_current_user, permissions_required
from templates.roles.permissions import Permissions, Role as PermRole
from templates.roles.database_roles import read_roles_for_user
from templates.roles.catalog import LEGACY, LEGACY_NAMES
from .throttle import reserve_attempt
from . import admin_scope as access
from . import mfa
from .mfa_routes import register_mfa_routes
from .policy import PASSWORD_HINT, valid_password, hash_password
from .session_security import credential_stamp
from .login_sessions import issue_session, revoke_session as revoke_login_session, revoke_user_sessions
from logger import logger
from templates.base.settings_utils import (
    is_registration_enabled, is_registration_requires_approval, get_setting
)
bluprint_user_routes = Blueprint('users', __name__, url_prefix='/users')
_DUMMY_HASH = hash_password(token_hex(32))

def update_effective_permissions():
    user_id = session.get('user_id')
    if user_id:
        user_roles = read_roles_for_user(user_id, db=db.session)
        effective_permissions = PermRole.get_effective_permissions(user_roles) - LEGACY
        session['permissions'] = [p.value for p in effective_permissions]

def _revoke_browser_login():
    mfa.discard_browser_challenges()
    if session.get('chat_push_session'):
        from templates.chat.push import revoke_session
        revoke_session()
    revoke_login_session()


def _finish_login(user, inventory_device=None):
    """Only call after password validation and, if enrolled, consumed MFA."""
    mfa.event(user, 'login')
    session.clear()
    issue_session(user.id)
    db.session.commit()
    session['user_id'] = user.id
    session['credential_stamp'] = credential_stamp(user)
    session['username'] = user.username
    if user.organization_id:
        session['current_org_id'] = user.organization_id
    update_effective_permissions()
    flash('Вход выполнен успешно!', 'success')
    logger.info("Вход пользователя id=%s выполнен успешно", user.id)
    if set(session['permissions']) == {Permissions.helpdesk_submit.value}:
        return redirect(url_for('index'))
    if inventory_device and 'inventory' in current_app.blueprints:
        return redirect(url_for('inventory.device', device_id=inventory_device))
    return redirect(url_for('index'))


@bluprint_user_routes.route('/login', methods=['GET', 'POST'])
def login():
    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        password = request.form.get('password', '')
        retry = reserve_attempt(username)
        if retry:
            flash('Слишком много попыток входа. Повторите позднее.', 'warning')
            return render_template('auth/login.html', registration_enabled=is_registration_enabled()), 429, {'Retry-After': str(retry)}
        user = User.query.filter_by(username=username).first()
        if check_password_hash(user.password_hash if user else _DUMMY_HASH, password) and user and user.is_active:
            verified_hash, verified_id = user.password_hash, user.id
            inventory_device = session.get('inventory_device')
            _revoke_browser_login()
            user = mfa.lock_user(verified_id)
            if not user or not user.is_active or user.password_hash != verified_hash:
                db.session.commit()
                session.clear()
                flash('Данные входа изменились. Войдите снова.', 'warning')
                return redirect(url_for('users.login'))
            if mfa.credential_for(user.id):
                token = mfa.create_challenge(user, 'login')
                db.session.commit()
                session.clear()
                session['mfa_login'] = token
                if inventory_device:
                    session['inventory_device'] = inventory_device
                return redirect(url_for('users.mfa_login'))
            return _finish_login(user, inventory_device)
        # No account data is written to the anonymous security counter.
        # The failed branch has only read the user, so end that transaction first.
        db.session.rollback()
        from templates.activity.security_signals import record_signal
        record_signal('login_failed')
        flash('Неверное имя пользователя или пароль', 'error')
        logger.warning("Неудачная попытка входа")
    return render_template('auth/login.html', registration_enabled=is_registration_enabled())


@bluprint_user_routes.route('/logout', methods=['POST'])
def logout():
    from templates.activity.audit import account_event
    user = get_current_user()
    if user:
        account_event(user, 'logout')
    if session.get('chat_push_session'):
        from templates.chat.push import revoke_session
        revoke_session()
    revoke_login_session()
    mfa.discard_browser_challenges()
    db.session.commit()
    session.clear()
    flash('Выход выполнен успешно!', 'success')
    logger.info("Пользователь вышел из системы")
    return redirect(url_for('index'))

@bluprint_user_routes.route('/profile')
@login_required
def profile():
    user = get_current_user()
    return render_template('auth/profile.html', user=user, mfa_enabled=bool(mfa.credential_for(user.id)))


@bluprint_user_routes.route('/profile/full-name', methods=['POST'])
@login_required
def update_profile_full_name():
    """Update only the signed-in user's display name; account status is untouched."""
    user = get_current_user()
    data = request.get_json(silent=True) if request.is_json else request.form
    if request.is_json and not isinstance(data, dict):
        return {'error': 'Ожидается объект JSON.'}, 400
    data = data or {}
    patronymic = ''
    last_name = data.get('last_name', '')
    first_name = data.get('first_name', '')
    if 'last_name' not in data and 'first_name' not in data:
        legacy_name = data.get('full_name', '')
        if not isinstance(legacy_name, str):
            legacy_name = ''
        parts = ' '.join(legacy_name.split()).split(' ', 2)
        last_name = parts[0] if parts else ''
        first_name = parts[1] if len(parts) > 1 else ''
        patronymic = parts[2] if len(parts) > 2 else ''
    elif 'patronymic' in data:
        patronymic = data.get('patronymic', '')
    else:
        legacy_parts = ' '.join((user.full_name or '').split()).split(' ', 2)
        patronymic = legacy_parts[2] if len(legacy_parts) > 2 else ''
    patronymic = ' '.join(patronymic.split()) if isinstance(patronymic, str) else ''
    last_name = ' '.join(last_name.split()) if isinstance(last_name, str) else ''
    first_name = ' '.join(first_name.split()) if isinstance(first_name, str) else ''
    full_name = ' '.join(part for part in (last_name, first_name, patronymic) if part)
    if not last_name or not first_name:
        message = 'Укажите фамилию и имя.'
        if request.is_json:
            return {'error': message}, 400
        flash(message, 'error')
        return redirect(url_for('users.profile'))
    if len(full_name) > 200 or any(len(part) > 100 for part in (last_name, first_name, patronymic)):
        message = 'ФИО не должно превышать 200 символов, каждое поле — 100.'
        if request.is_json:
            return {'error': message}, 400
        flash(message, 'error')
        return redirect(url_for('users.profile'))

    user.last_name, user.first_name = last_name, first_name
    user.patronymic, user.full_name = patronymic or None, full_name
    db.session.commit()
    logger.info('Пользователь обновил ФИО: id=%s', user.id)
    if request.is_json:
        return {'ok': True, 'full_name': user.full_name, 'last_name': last_name,
                'first_name': first_name, 'is_active': user.is_active}
    flash('ФИО сохранено. Учётная запись осталась активной.', 'success')
    return redirect(url_for('users.profile'))


@bluprint_user_routes.route('/profile/avatar', methods=['POST'])
@login_required
def upload_profile_avatar():
    user = get_current_user()
    # Include multipart headers/boundaries in the request cap; file data itself
    # is separately limited below to 5 MiB.
    if request.content_length and request.content_length > 5 * 1024 * 1024 + 128 * 1024:
        flash('Размер изображения должен быть не более 5 МиБ.', 'error')
        return redirect(url_for('users.profile'))
    upload = request.files.get('avatar')
    if not upload or not upload.filename:
        flash('Выберите изображение для аватара.', 'error')
        return redirect(url_for('users.profile'))
    raw = upload.read(5 * 1024 * 1024 + 1)
    if not raw or len(raw) > 5 * 1024 * 1024:
        flash('Размер изображения должен быть не более 5 МиБ.', 'error')
        return redirect(url_for('users.profile'))
    try:
        image = Image.open(BytesIO(raw))
        if image.format not in {'JPEG', 'PNG', 'WEBP'}:
            raise ValueError('Поддерживаются только JPEG, PNG и WebP.')
        if image.width < 1 or image.height < 1 or image.width * image.height > 25_000_000:
            raise ValueError('Слишком большое разрешение изображения.')
        image = image.convert('RGB')
        image.thumbnail((512, 512))
        output = BytesIO()
        image.save(output, format='JPEG', quality=88, optimize=True)
    except (UnidentifiedImageError, OSError, ValueError):
        flash('Не удалось прочитать изображение. Выберите JPEG, PNG или WebP.', 'error')
        return redirect(url_for('users.profile'))

    avatar_dir = Path(current_app.instance_path) / 'avatars'
    avatar_dir.mkdir(parents=True, exist_ok=True)
    filename = f'user-{user.id}.jpg'
    temporary = avatar_dir / f'.{filename}.{token_hex(8)}.tmp'
    temporary.write_bytes(output.getvalue())
    os.replace(temporary, avatar_dir / filename)
    user.avatar = filename
    db.session.commit()
    flash('Аватар обновлён.', 'success')
    return redirect(url_for('users.profile'))


@bluprint_user_routes.get('/avatar/<int:user_id>')
@login_required
def profile_avatar(user_id):
    # Avatars are user profile data; only authenticated users may view them.
    user = db.session.get(User, user_id)
    if not user or not user.avatar or user.avatar != f'user-{user.id}.jpg':
        abort(404)
    response = send_from_directory(
        Path(current_app.instance_path) / 'avatars', user.avatar,
        mimetype='image/jpeg', max_age=3600,
    )
    response.headers['X-Content-Type-Options'] = 'nosniff'
    return response


def _reauth_limit(username):
    retry = reserve_attempt(username)
    if retry:
        return ('Слишком много попыток. Повторите позднее.', 429, {'Retry-After': str(retry)})


def _reauth_factor(user):
    access.admin_csrf()
    return mfa.consume_factor(user.id, request.form.get('mfa_code', ''))


def _rotate_password(user, previous_hash, password):
    # A concurrent password reset or session revocation must win over stale credentials.
    updated = User.query.filter_by(id=user.id, password_hash=previous_hash, is_active=True).update(
        {User.password_hash: hash_password(password)}, synchronize_session=False)
    if updated != 1:
        db.session.rollback()
        session.clear()
        return False
    db.session.refresh(user)
    stamp = credential_stamp(user)
    revoke_user_sessions(user.id)
    mfa.clear_challenges(user.id)
    issue_session(user.id)
    db.session.commit()
    session['credential_stamp'] = stamp
    return True


@bluprint_user_routes.route('/sessions/revoke-others', methods=['POST'])
@login_required
def revoke_other_sessions():
    user = get_current_user()
    previous_hash = user.password_hash
    limited = _reauth_limit(user.username)
    if limited:
        return limited
    user = mfa.lock_current(user)
    password = request.form.get('current_password', '')
    if not check_password_hash(previous_hash, password):
        flash('Неверный текущий пароль. Другие сеансы не изменены.', 'error')
    elif mfa.credential_for(user.id) and not _reauth_factor(user):
        flash('Неверный или уже использованный код MFA.', 'error')
    elif not _rotate_password(user, previous_hash, password):
        flash('Данные входа изменились. Войдите снова.', 'warning')
        return redirect(url_for('users.login'))
    else:
        logger.info('Отозваны другие сеансы пользователя id=%s', user.id)
        flash('На других устройствах потребуется повторный вход.', 'success')
    return redirect(url_for('users.profile'))


@bluprint_user_routes.route('/change_password', methods=['GET', 'POST'])
@login_required
def change_password():
    user = get_current_user()
    if request.method == 'POST':
        previous_hash = user.password_hash
        limited = _reauth_limit(user.username)
        if limited:
            return limited
        user = mfa.lock_current(user)
        old_password = request.form.get('old_password', '')
        new_password = request.form.get('new_password')
        confirm_password = request.form.get('confirm_password')
    
        if not check_password_hash(previous_hash, old_password):
            flash('Неверный старый пароль', 'error')
            logger.error("Проверка старого пароля не прошла для пользователя %s", user.username)
        elif new_password != confirm_password:
            flash('Новые пароли не совпадают', 'error')
            logger.warning("Новые пароли не совпадают для пользователя %s", user.username)
        elif not valid_password(new_password):
            flash(PASSWORD_HINT, 'error')
            logger.error("Пароль слишком короткий для пользователя %s", user.username)
        elif mfa.credential_for(user.id) and not _reauth_factor(user):
            flash('Неверный или уже использованный код MFA.', 'error')
        elif not _rotate_password(user, previous_hash, new_password):
            flash('Данные входа изменились. Войдите снова.', 'warning')
            return redirect(url_for('users.login'))
        else:
            flash('Пароль успешно изменен', 'success')
            logger.info("Пароль обновлен для пользователя %s", user.username)
            from templates.helpdesk.applicant import applicant_only
            return redirect(url_for('index' if applicant_only() else 'users.profile'))
    return render_template('auth/change_password.html', mfa_enabled=bool(mfa.credential_for(user.id)))

# User administration is scoped server-side, independently of menu visibility.
def _user_admin_page():
    rights = access.current_right_names()
    users = access.visible_users().order_by(User.username, User.id).all()
    allowed_ids = {user.id for user in users if access.can_manage_target(user, rights)}
    return render_template('auth/admin_panel.html', users=users, manageable_ids=allowed_ids,
                           can_create=Permissions.users_manage.value in rights)


@bluprint_user_routes.route('/admin')
@permissions_required([Permissions.users_read, Permissions.users_manage])
def admin_panel():
    return _user_admin_page()


def _profile_values():
    username = request.form.get('username', '').strip()
    last_name = ' '.join((request.form.get('last_name') or '').split())
    first_name = ' '.join((request.form.get('first_name') or '').split())
    patronymic = ' '.join((request.form.get('patronymic') or '').split())
    full_name = ' '.join(part for part in (last_name, first_name, patronymic) if part)
    if not 1 <= len(username) <= 100 or any(ord(c) < 32 or ord(c) == 127 for c in username) or not last_name or not first_name:
        abort(400, description='Укажите логин, фамилию и имя.')
    if len(full_name) > 200 or any(len(part) > 100 for part in (last_name, first_name, patronymic)):
        abort(400, description='Отображаемое имя слишком длинное.')
    email = (request.form.get('email') or '').strip() or None
    if email and len(email) > 100:
        abort(400, description='Email слишком длинный.')
    return dict(username=username, full_name=full_name, last_name=last_name, first_name=first_name,
                patronymic=patronymic or None, email=email)


@bluprint_user_routes.route('/admin/create', methods=['GET', 'POST'])
@permissions_required([Permissions.users_manage])
def create_user():
    rights = access.lock_admin_changes() if request.method == 'POST' else access.current_right_names()
    access.require_rights(rights, Permissions.users_manage)
    organizations, all_mode = access.user_admin_scope()
    if request.method == 'POST':
        access.admin_csrf()
        values = _profile_values()
        password = request.form.get('password', '')
        if not valid_password(password):
            abort(400, description=PASSWORD_HINT)
        if User.query.filter_by(username=values['username']).first():
            abort(409, description='Пользователь с таким логином уже существует.')
        org_id = access.parse_organization(request.form.get('organization_id'), rights)
        role_ids = access.parse_roles(request.form.getlist('roles'), rights)
        user = User(**values, password_hash=hash_password(password), is_active=True, organization_id=org_id)
        db.session.add(user)
        db.session.flush()
        db.session.add_all([UserRole(user_id=user.id, role_id=role_id) for role_id in role_ids])
        access.admin_event('user_permissions', user.id, 'create', user.organization_id)
        db.session.commit()
        flash('Пользователь успешно создан', 'success')
        return redirect(url_for('users.admin_panel'))
    return render_template('auth/create_user.html', roles=access.assignable_roles(rights),
                           organizations=organizations, all_mode=all_mode, legacy_permission_names=LEGACY_NAMES)


@bluprint_user_routes.route('/admin/edit/<int:user_id>', methods=['GET', 'POST'])
@permissions_required([Permissions.users_manage])
def edit_user(user_id):
    rights = access.lock_admin_changes() if request.method == 'POST' else access.current_right_names()
    user = access.target_or_404(user_id, rights, lock=request.method == 'POST')
    organizations, all_mode = access.user_admin_scope()
    if request.method == 'POST':
        access.admin_csrf()
        values = _profile_values()
        if User.query.filter(User.username == values['username'], User.id != user.id).first():
            abort(409, description='Пользователь с таким логином уже существует.')
        new_password = request.form.get('new_password', '')
        if new_password and not valid_password(new_password):
            abort(400, description=PASSWORD_HINT)
        org_id = access.parse_organization(request.form.get('organization_id'), rights)
        role_ids = access.parse_roles(request.form.getlist('roles'), rights)
        active = request.form.get('is_active') in ('1', 'on', 'true')
        access.protect_last_superadmin(user, proposed_roles=role_ids, active=active)
        for key, value in values.items():
            setattr(user, key, value)
        user.organization_id, user.is_active = org_id, active
        if new_password:
            user.password_hash = hash_password(new_password)
        UserRole.query.filter_by(user_id=user.id).delete()
        db.session.add_all([UserRole(user_id=user.id, role_id=role_id) for role_id in role_ids])
        access.admin_event('user_permissions', user.id, 'update', user.organization_id)
        revoke_user_sessions(user.id)
        db.session.commit()
        flash('Пользователь успешно обновлен', 'success')
        return redirect(url_for('users.admin_panel'))
    role_ids = {ur.role_id for ur in UserRole.query.filter_by(user_id=user.id).all()}
    all_roles = access.assignable_roles(rights)
    for role in all_roles:
        role.checked = role.id in role_ids
    return render_template('auth/edit_user.html', user=user, roles=all_roles,
                           organizations=organizations, all_mode=all_mode, legacy_permission_names=LEGACY_NAMES)


@bluprint_user_routes.post('/admin/delete/<int:user_id>')
@permissions_required([Permissions.users_manage])
def delete_user(user_id):
    rights = access.lock_admin_changes()
    access.admin_csrf()
    user = access.target_or_404(user_id, rights, lock=True)
    access.protect_last_superadmin(user, active=False)
    # Preserve references and audit history. Deactivation is intentionally reversible.
    user.is_active = False
    access.admin_event('user_permissions', user.id, 'update', user.organization_id)
    revoke_user_sessions(user.id)
    db.session.commit()
    flash('Учётная запись деактивирована. История действий сохранена.', 'success')
    return redirect(url_for('users.admin_panel'))


@bluprint_user_routes.route('/users')
@permissions_required([Permissions.users_read, Permissions.users_manage])
def users():
    return _user_admin_page()


@bluprint_user_routes.post('/admin/toggle_active/<int:user_id>')
@permissions_required([Permissions.users_manage])
def toggle_user_active(user_id):
    rights = access.lock_admin_changes()
    access.admin_csrf()
    user = access.target_or_404(user_id, rights, lock=True)
    access.protect_last_superadmin(user, active=not user.is_active)
    user.is_active = not user.is_active
    access.admin_event('user_permissions', user.id, 'update', user.organization_id)
    revoke_user_sessions(user.id)
    db.session.commit()
    flash(f'Пользователь {user.username} {"активирован" if user.is_active else "деактивирован"}', 'success')
    return redirect(url_for('users.admin_panel'))


@bluprint_user_routes.route('/register', methods=['GET', 'POST'])
def register():
    if not is_registration_enabled():
        flash('Регистрация новых пользователей отключена', 'warning')
        return redirect(url_for('users.login'))

    if request.method == 'POST':
        username = request.form.get('username', '').strip()
        last_name = ' '.join((request.form.get('last_name') or '').split())
        first_name = ' '.join((request.form.get('first_name') or '').split())
        patronymic = ' '.join((request.form.get('patronymic') or '').split())
        full_name = ' '.join(part for part in (last_name, first_name, patronymic) if part)
        password = request.form.get('password', '')
        email = request.form.get('email', '')

        if not 1 <= len(username) <= 100:
            flash('Введите логин длиной до 100 символов', 'error')
        elif not last_name or not first_name:
            flash('Укажите фамилию и имя.', 'error')
        elif len(last_name) > 100 or len(first_name) > 100 or len(patronymic) > 100 or len(full_name) > 200:
            flash('Отображаемое имя не должно превышать 200 символов.', 'error')
        elif not valid_password(password):
            flash(PASSWORD_HINT, 'error')
        elif User.query.filter_by(username=username).first():
            flash('Пользователь с таким логином уже существует', 'error')
        else:
            # Определяем активность в зависимости от настройки подтверждения
            is_active = not is_registration_requires_approval()
            org_id = get_setting('default_organization_on_register', '')
            org_id = int(org_id) if org_id and org_id.isdigit() else None

            user = User(
                username=username,
                password_hash=hash_password(password),
                email=email,
                full_name=full_name or None,
                last_name=last_name,
                first_name=first_name,
                patronymic=patronymic or None,
                is_active=is_active,
                organization_id=org_id
            )
            assigned_role = Role.query.filter_by(name='Reader').first()
            if not assigned_role:
                flash('Роль для регистрации не настроена. Обратитесь к администратору.', 'error')
                return render_template('auth/register.html')
            db.session.add(user)
            db.session.flush()
            db.session.add(UserRole(user_id=user.id, role_id=assigned_role.id))
            db.session.commit()

            if is_active:
                flash('Регистрация успешна! Войдите в систему.', 'success')
                return redirect(url_for('users.login'))
            else:
                flash('Регистрация успешна! Ожидайте подтверждения администратора.', 'info')
                return redirect(url_for('users.login'))

    return render_template('auth/register.html')

# All MFA endpoints live on the existing users blueprint. There are no other
# routes that grant an authenticated session after password-only verification.
register_mfa_routes(bluprint_user_routes, _finish_login)
