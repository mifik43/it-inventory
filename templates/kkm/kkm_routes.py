import json
import queue
import re
import uuid
from datetime import datetime
from hmac import compare_digest

import httpx
from flask import (Blueprint, render_template, jsonify, request,
                   Response, abort, current_app, session, redirect, url_for)
from templates.base.requirements import (
    login_required, get_current_user,
    get_current_user_permissions,
)
from models import User, db, KKMAllowedDestination, KKMSecurityEvent
from templates.auth.login_sessions import session_valid
from templates.auth.session_security import credential_stamp, browser_csrf_token
from templates.auth import admin_scope
from templates.base.module_registry import is_module_enabled
from templates.roles.database_roles import read_roles_for_user
from templates.roles.permissions import Permissions, Role
from sqlalchemy.exc import IntegrityError
from itsdangerous import URLSafeTimedSerializer, BadSignature
from .kkm_networks import DestinationDenied, TransportError, parse_network, available_rules, readiness, connection_url, equipment_request, journal, target

from . import uptime
from templates.kkm.kkm_config import (
    load_objects, edit_objects, get_object_by_id, save_server_settings, RegistryError, RegistryConflict, registry_status,
)
from templates.kkm.kkm_service import (
    STATUS_CACHE, DEVICES_TOPOLOGY_CACHE, TOPOLOGY_LOCK, save_devices_cache,
    GLOBAL_SETTINGS, SERVER_BUILD_ID, get_cached_or_fetch_status,
    parse_html_table, broadcaster, load_all_repair_logs,
    delete_repair_logs, get_kkt_firmware_registry, poll_batch, invalidate_poll_cache,
    safe_value, REPAIR_LOCK, ACTIVE_REPAIR_THREADS
)
from templates.kkm.kkm_logger import (
    MEMORY_LOGS_WINDOW, get_system_logs, clear_system_logs, log_action, unregister_viewer
)

bluprint_kkm = Blueprint(
    'kkm', __name__,
    url_prefix='/kkm',
)


def _has_global_kkm_access(permissions):
    return (Permissions.organizations_manage_all in permissions
            and bool({Permissions.kkm_read, Permissions.kkm_manage}.intersection(permissions)))


@bluprint_kkm.before_request
def require_global_kkm_access():
    """The shared KKM registry contains devices belonging to multiple entities."""
    user = get_current_user()
    permissions = get_current_user_permissions()
    if not user or not _has_global_kkm_access(permissions):
        abort(403)
    if (request.method not in ('GET', 'HEAD', 'OPTIONS')
            and request.endpoint != 'kkm.handle_close_viewer'
            and Permissions.kkm_manage not in permissions):
        abort(403)


@bluprint_kkm.errorhandler(RegistryConflict)
def registry_conflict(_error):
    return jsonify(error='Объект ККМ связан с CMDB. Сначала удалите связи и элемент карты.'), 409


@bluprint_kkm.errorhandler(RegistryError)
def registry_unavailable(_error):
    current_app.logger.warning('KKM registry is unavailable; verify the database, legacy file and vault key')
    return jsonify(error='Реестр ККМ недоступен. Проверьте состояние базы данных и ключ хранилища.'), 503


@bluprint_kkm.context_processor
def kkm_permissions():
    perms = set(get_current_user_permissions())
    return {'can_manage_kkm': Permissions.kkm_manage in perms,
            'can_operate_kkm': OPERATE_RIGHTS.issubset(perms),
            'can_manage_kkm_networks': NETWORK_RIGHTS.issubset(perms),
            'can_view_kkm_incidents': Permissions.sites_read in perms and is_module_enabled('sites'),
            'kkm_csrf': browser_csrf_token()}


OPERATE_RIGHTS = {Permissions.kkm_manage, Permissions.kkm_operate, Permissions.organizations_manage_all}
NETWORK_RIGHTS = {Permissions.kkm_manage, Permissions.kkm_networks_manage,
                  Permissions.roles_manage, Permissions.organizations_manage_all}


def _require_rights(rights):
    if not rights.issubset(get_current_user_permissions()):
        abort(403)


def _operation_csrf():
    supplied = request.headers.get('X-KKM-CSRF', '')
    expected = session.get('browser_csrf_token', '')
    if not supplied or not expected or not supplied.isascii() or not compare_digest(supplied, expected):
        abort(403)


def _approval_token(obj):
    # Signed preview binds explicit approval to the address actually shown.
    return URLSafeTimedSerializer(current_app.secret_key, salt='kkm-target-approval').dumps(
        [obj['id'], obj['host'], obj['port'], obj.get('scheme', 'http')])


@bluprint_kkm.route('/security')
@login_required
def security_policy():
    _require_rights(NETWORK_RIGHTS)
    rules = available_rules()
    error = None
    try:
        # Metadata only; not a single device is contacted by this preview.
        preview = []
        for obj in load_objects():
            approvable = False
            try:
                address, _, _ = target(obj)
                parse_network(str(address))
                approvable = True
            except DestinationDenied:
                pass
            preview.append(dict(id=obj['id'], city=obj['city'], name=obj['name'], host=obj['host'],
                                port=obj['port'], scheme=obj.get('scheme', 'http'), approvable=approvable,
                                reason=readiness(obj, rules=rules), approval_token=_approval_token(obj)))
    except RegistryError:
        preview = []
        error = 'Реестр недоступен. Проверьте ключ хранилища и состояние базы.'
    events = KKMSecurityEvent.query.order_by(KKMSecurityEvent.id.desc()).limit(100).all()
    return render_template('kkm/security.html', rules=rules, preview=preview, events=events, error=error)


@bluprint_kkm.post('/security/add')
@login_required
def add_destination():
    _require_rights(NETWORK_RIGHTS)
    admin_scope.admin_csrf()
    admin_scope.require_rights(admin_scope.lock_admin_changes(), *NETWORK_RIGHTS)
    try:
        network, private = parse_network(request.form.get('network'))
    except DestinationDenied as exc:
        abort(400, description=str(exc))
    port = request.form.get('port', type=int)
    if not port or not 1 <= port <= 65535:
        abort(400, description='Укажите точный порт.')
    legacy_http = request.form.get('legacy_http') == '1'
    auto_repair = request.form.get('auto_repair') == '1'
    if legacy_http and not private and request.form.get('confirmed_public_http') != '1':
        abort(400, description='Публичный HTTP требует отдельного подтверждения передачи пароля без TLS.')
    if auto_repair and ((legacy_http and not private) or not OPERATE_RIGHTS.issubset(get_current_user_permissions())):
        abort(403, description='Авторемонт публичного HTTP запрещён.')
    if request.form.get('confirmed') != '1':
        abort(400, description='Подтвердите проверку адреса и назначения.')
    if KKMAllowedDestination.query.count() >= 512:
        abort(409, description='Достигнут лимит правил.')
    rule = KKMAllowedDestination(network=str(network), port=port, legacy_http=legacy_http, auto_repair=auto_repair)
    db.session.add(rule)
    try:
        db.session.flush()
        journal('allow_destination', 'created', actor_id=get_current_user().id,
                destination=f'{network}:{port}; HTTP={int(legacy_http)}; auto={int(auto_repair)}',
                connection=db.session.connection())
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, description='Такое правило уже есть. Отзовите его перед заменой.')
    invalidate_poll_cache()
    return redirect(url_for('kkm.security_policy'), code=303)


@bluprint_kkm.post('/security/approve-selected')
@login_required
def approve_selected_destinations():
    _require_rights(NETWORK_RIGHTS)
    admin_scope.admin_csrf()
    admin_scope.require_rights(admin_scope.lock_admin_changes(), *NETWORK_RIGHTS)
    tokens = request.form.getlist('object_id')
    if not tokens or len(tokens) > 512 or len(tokens) != len(set(tokens)) or request.form.get('confirmed') != '1':
        abort(400, description='Выберите и подтвердите конкретные объекты.')
    serializer = URLSafeTimedSerializer(current_app.secret_key, salt='kkm-target-approval')
    approved = {}
    try:
        for token in tokens:
            if len(token) > 2048:
                raise ValueError()
            oid, host, port, scheme = serializer.loads(token, max_age=900)
            if oid in approved:
                raise ValueError()
            approved[oid] = (host, port, scheme)
    except (BadSignature, ValueError, TypeError):
        abort(409, description='Предпросмотр устарел. Обновите страницу.')
    objects = load_objects(list(approved))
    if {obj['id'] for obj in objects} != set(approved) or any(
        approved[obj['id']] != (obj['host'], obj['port'], obj.get('scheme', 'http')) for obj in objects
    ):
        abort(409, description='Адрес или порт изменился. Обновите страницу.')
    new = {}
    for obj in objects:
        try:
            address, port, scheme = target(obj)
            network, private = parse_network(str(address))
        except DestinationDenied as exc:
            abort(400, description=str(exc))
        legacy = scheme == 'http'
        if legacy and request.form.get('confirmed_http') != '1':
            abort(400, description='Подтвердите незашифрованный HTTP.')
        if legacy and not private and request.form.get('confirmed_public_http') != '1':
            abort(400, description='Подтвердите передачу паролей по публичному HTTP без TLS.')
        key = str(network), port
        new[key] = new.get(key, False) or legacy

    rules = {(rule.network, rule.port): rule for rule in KKMAllowedDestination.query.all()}
    missing = {key: legacy for key, legacy in new.items() if key not in rules}
    if len(rules) + len(missing) > 512:
        abort(409, description='Достигнут лимит правил.')
    for key, legacy in new.items():
        existing = rules.get(key)
        if existing and legacy and not existing.legacy_http:
            abort(409, description='Для одного из адресов существует HTTPS-правило. Отзовите его перед заменой на HTTP.')
    actor_id = get_current_user().id
    for (network, port), legacy in missing.items():
        db.session.add(KKMAllowedDestination(network=network, port=port, legacy_http=legacy, auto_repair=False))
        journal('allow_destination', 'created', actor_id=actor_id,
                destination=f'{network}:{port}; HTTP={int(legacy)}; auto=0', connection=db.session.connection())
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        abort(409, description='Правила изменились; обновите страницу.')
    invalidate_poll_cache()
    return redirect(url_for('kkm.security_policy'), code=303)


@bluprint_kkm.post('/security/<int:rule_id>/revoke')
@login_required
def revoke_destination(rule_id):
    _require_rights(NETWORK_RIGHTS)
    admin_scope.admin_csrf()
    admin_scope.require_rights(admin_scope.lock_admin_changes(), *NETWORK_RIGHTS)
    rule = KKMAllowedDestination.query.filter_by(id=rule_id).with_for_update().first_or_404()
    journal('revoke_destination', 'revoked', actor_id=get_current_user().id,
            destination=f'{rule.network}:{rule.port}', connection=db.session.connection())
    db.session.delete(rule)
    db.session.commit()
    invalidate_poll_cache()
    return redirect(url_for('kkm.security_policy'), code=303)


# ==================== СТРАНИЦЫ ====================

@bluprint_kkm.route('/')
@login_required
def index():
    return render_template('kkm/index.html')


@bluprint_kkm.route('/cards')
@login_required
def cards():
    return render_template('kkm/cards.html')


@bluprint_kkm.route('/kkt-firmware')
@login_required
def kkt_firmware():
    return render_template('kkm/kkt_firmware.html')


@bluprint_kkm.route('/auto-repair-log')
@login_required
def auto_repair_log():
    return render_template('kkm/auto_repair_log.html')


# ==================== SSE ====================

# Idle streams must notice revocation even when the broadcaster is silent.
SSE_HEARTBEAT_SECONDS = 15


def _stream_authorized(app, user_id, nonce, stamp):
    """Use a fresh DB/session scope for each check; never retain it across yields."""
    with app.app_context():
        user = db.session.get(User, user_id)
        if (not user or not user.is_active or not isinstance(stamp, str)
                or not compare_digest(stamp, credential_stamp(user))
                or not session_valid(user_id, nonce) or not is_module_enabled('kkm')):
            return False
        permissions = Role.get_effective_permissions(read_roles_for_user(user_id, db=db.session))
        return _has_global_kkm_access(permissions)


@bluprint_kkm.route('/api/events')
@login_required
def stream_events():
    if not is_module_enabled('kkm'):
        abort(403)
    app = current_app._get_current_object()
    user_id = get_current_user().id
    nonce = session.get('login_nonce')
    stamp = session.get('credential_stamp')

    def stream():
        q = None
        try:
            # The response may start iterating after the request context has
            # ended (or after revocation). No listener until then.
            if not _stream_authorized(app, user_id, nonce, stamp):
                return
            q = broadcaster.listen()
            if not _stream_authorized(app, user_id, nonce, stamp):
                return
            init_msg = json.dumps({"type": "connected", "build_id": SERVER_BUILD_ID})
            yield f"data: {init_msg}\n\n"
            while True:
                try:
                    msg = q.get(timeout=SSE_HEARTBEAT_SECONDS)
                except queue.Empty:
                    msg = ": keepalive\n\n"
                # Check immediately before every new event or heartbeat,
                # even if it was queued while the stream was authorized.
                if not _stream_authorized(app, user_id, nonce, stamp):
                    return
                yield msg
        except GeneratorExit:
            pass
        except Exception:
            # Fail closed on DB/check errors. Avoid logging event payloads.
            app.logger.warning('KKM event stream terminated after a stream or authorization error')
        finally:
            if q is not None:
                broadcaster.remove_listener(q)

    return Response(stream(), mimetype="text/event-stream", headers={
        "Cache-Control": "no-store",
        "X-Accel-Buffering": "no"
    })


# ==================== СИСТЕМНЫЕ ЛОГИ ====================

@bluprint_kkm.route('/api/system/logs', methods=['GET', 'DELETE'])
@login_required
def handle_system_logs():
    if request.method == 'DELETE':
        clear_system_logs()
        return jsonify({"success": True, "message": "Журнал KKM очищен"})

    viewer_id = request.args.get("viewer_id", "").strip()
    categories_param = request.args.get("categories", "")
    categories = [c.strip() for c in categories_param.split(",") if c.strip()] if categories_param else None
    search = request.args.get("search", "").strip() or None
    limit = max(1, min(request.args.get("limit", 100, type=int), MEMORY_LOGS_WINDOW))
    offset = max(0, request.args.get("offset", 0, type=int))
    logs, total = get_system_logs(viewer_id, categories, search, limit, offset)
    return jsonify(success=True, logs=logs, count=len(logs), total=total,
                   limit=limit, offset=offset, window=MEMORY_LOGS_WINDOW)


@bluprint_kkm.route('/api/system/logs/viewer/close', methods=['POST'])
@login_required
def handle_close_viewer():
    data = request.json or {}
    viewer_id = data.get("viewer_id", "")
    if viewer_id:
        unregister_viewer(viewer_id)
    return jsonify({"success": True})


@bluprint_kkm.get('/incidents')
@login_required
def incidents():
    from .incident_automation import journal
    return journal()


@bluprint_kkm.post('/incidents/configure')
@login_required
def configure_incidents():
    from .incident_automation import configure
    return configure()


# ==================== ОБЪЕКТЫ ====================

_FIELDS = ('id', 'city', 'name', 'host', 'port', 'user', 'legal_entity', 'address',
           'atol_subscription', 'kkt_sn_manual', 'scheme')


def _public_object(obj):
    return {key: obj[key] for key in _FIELDS if key in obj}


def _object(data, old=None):
    if not isinstance(data, dict):
        abort(400)
    obj = dict(old or {})
    obj.update(_public_object(data))
    if not isinstance(obj.get('id'), str) or not re.fullmatch(r'[\w.-]{1,128}', obj['id']):
        abort(400)
    if any(not isinstance(obj.get(k), str) or not obj[k].strip() for k in ('city', 'name', 'host')):
        abort(400)
    if not re.fullmatch(r'[\w.-]+', obj['host']):
        abort(400)
    try:
        obj['port'] = int(obj.get('port', 50578))
    except (TypeError, ValueError):
        abort(400)
    if not 1 <= obj['port'] <= 65535:
        abort(400)
    obj.setdefault('user', 'Admin')
    obj.setdefault('scheme', 'http')
    if obj['scheme'] not in ('http', 'https'):
        abort(400)
    if old and (obj['host'], obj['port'], obj['user'], obj['scheme']) != (old['host'], old['port'], old.get('user', 'Admin'), old.get('scheme', 'http')):
        obj.pop('password', None)
    if 'password' in data:
        obj['password'] = data['password']
    if not all(isinstance(value, str) for key, value in obj.items() if key != 'port'):
        abort(400)
    return obj


def _invalidate_objects(ids):
    invalidate_poll_cache(ids)
    with TOPOLOGY_LOCK:
        for oid in ids:
            DEVICES_TOPOLOGY_CACHE.pop(oid, None)
        save_devices_cache(DEVICES_TOPOLOGY_CACHE)


@bluprint_kkm.route('/api/objects')
@login_required
def get_objects_list():
    rules = available_rules()
    response = jsonify([dict(_public_object(obj), scheme=obj.get('scheme', 'http'),
                             connection_error=readiness(obj, rules=rules)) for obj in load_objects()])
    response.headers['X-KKM-Registry-State'] = registry_status()['state']
    return response


@bluprint_kkm.route('/api/objects', methods=['POST'])
@login_required
def add_object():
    data = request.json
    if not isinstance(data, dict):
        abort(400)
    # Идентификаторы не переиспользуем, к ним привязаны площадки и история.
    obj = _object(dict(data, id='obj_' + uuid.uuid4().hex))
    with edit_objects() as objects:
        objects.append(obj)
    log_action(f"Добавлен объект: {obj['id']}")
    return jsonify(success=True, object=_public_object(obj))


@bluprint_kkm.route('/api/objects/<obj_id>', methods=['PUT', 'DELETE'])
@login_required
def update_object(obj_id):
    with edit_objects() as objects:
        idx = next((i for i, o in enumerate(objects) if o['id'] == obj_id), None)
        if idx is None:
            return jsonify(error="Объект не найден"), 404
        if request.method == 'DELETE':
            objects.pop(idx)
            action = 'Удалён'
        else:
            data = request.json
            if not isinstance(data, dict):
                abort(400)
            objects[idx] = _object(dict(data, id=obj_id), objects[idx])
            action = 'Обновлён'
    _invalidate_objects([obj_id])
    log_action(f"{action} объект: {obj_id}")
    return jsonify(success=True)


@bluprint_kkm.route('/api/objects/import', methods=['POST'])
@login_required
def import_objects():
    data = request.json
    if not isinstance(data, list) or not data:
        return jsonify(error="Ожидается непустой массив объектов"), 400
    with edit_objects() as objects:
        if request.args.get('restore') == '1' and objects:
            return jsonify(error='Реестр уже содержит объекты; восстановление отменено.'), 409
        old = {obj['id']: obj for obj in objects}
        imported = []
        ids = set()
        for item in data:
            obj = _object(item)
            oid = obj['id']
            if oid in ids:
                return jsonify(error="Повторяется ID объекта"), 400
            ids.add(oid)
            prev = old.get(oid)
            if prev and all(obj[k] == prev.get(k, 'http' if k == 'scheme' else 'Admin' if k == 'user' else None) for k in ('host', 'port', 'user', 'scheme')):
                obj.setdefault('password', prev.get('password', ''))
            imported.append(obj)
        objects[:] = imported
    _invalidate_objects(ids.union(old))
    log_action(f"Импортирован список из {len(objects)} объектов")
    return jsonify(success=True, count=len(objects))


# ==================== СТАТУСЫ / ОПРОС ====================

@bluprint_kkm.route('/api/object/<obj_id>/status')
@login_required
def get_single_status(obj_id):
    obj = get_object_by_id(obj_id)
    if not obj:
        return jsonify({"error": "Объект не найден"}), 404
    force = request.args.get("force", "false").lower() == "true"
    if force:
        log_action("Принудительный опрос", f"{obj.get('city')} - {obj.get('name')}")
    return jsonify(get_cached_or_fetch_status(obj, force=force))


@bluprint_kkm.route('/api/status')
@login_required
def get_all_status():
    ids = request.args.getlist('id')
    if len(ids) > 20 or len(set(ids)) != len(ids) or any(not re.fullmatch(r'[\w.-]{1,128}', item) for item in ids):
        abort(400)
    objects = load_objects(ids or None)
    force = request.args.get('force') == 'true'
    return jsonify(poll_batch(objects, current_app._get_current_object(), force=force))


# ==================== НАСТРОЙКИ ====================

@bluprint_kkm.route('/api/settings', methods=['GET', 'POST'])
@login_required
def server_settings():
    if request.method == 'POST':
        data = request.json
        if not isinstance(data, dict):
            abort(400)
        updated = GLOBAL_SETTINGS.copy()
        operation_keys = ('auto_repair', 'repair_target_sber', 'repair_target_atol',
                          'repair_target_printer', 'repair_method', 'repair_max_attempts',
                          'repair_retry_interval_min', 'repair_cooldown_hours')
        changing_repair = any(key in data and data[key] != updated.get(key) for key in operation_keys)
        if changing_repair:
            _require_rights(OPERATE_RIGHTS)
            _operation_csrf()
        if data.get('auto_repair') is True and not updated.get('auto_repair'):
            if data.get('confirm_auto_repair') is not True:
                abort(400, description='Необходимо явное подтверждение включения авторемонта.')
            updated['auto_repair_actor_id'] = get_current_user().id
        if data.get('auto_repair') is False:
            updated.pop('auto_repair_actor_id', None)
        for key in ('auto_repair', 'repair_target_sber', 'repair_target_atol', 'repair_target_printer'):
            if key in data:
                if not isinstance(data[key], bool):
                    abort(400)
                updated[key] = data[key]
        for key, low, high in [('poll_interval', 0, 86400), ('repair_max_attempts', 1, 5),
                               ('repair_retry_interval_min', 1, 60), ('repair_cooldown_hours', 1, 24)]:
            if key in data:
                if type(data[key]) is not int or not low <= data[key] <= high:
                    abort(400)
                updated[key] = data[key]
        if 'repair_method' in data:
            if data['repair_method'] != 'reboot_server':
                abort(400)
            updated['repair_method'] = data['repair_method']
        if changing_repair:
            if updated.get('auto_repair') and updated.get('repair_method') != 'reboot_server':
                abort(400, description='Авторемонт допускает только перезапуск службы.')
            journal('auto_settings', 'enabled' if updated.get('auto_repair') else 'disabled',
                    actor_id=get_current_user().id)
        save_server_settings(updated)
        GLOBAL_SETTINGS.update(updated)
        if 'auto_repair_actor_id' not in updated:
            GLOBAL_SETTINGS.pop('auto_repair_actor_id', None)
        broadcaster.broadcast("settings_updated", _public_settings())
        log_action("Обновлены настройки KKM-сервера")
    return jsonify(_public_settings())


def _public_settings():
    return {key: value for key, value in GLOBAL_SETTINGS.items() if key != 'auto_repair_actor_id'}


# ==================== КОМАНДЫ ====================

def _manual_command(obj_id, action, endpoint):
    _require_rights(OPERATE_RIGHTS)
    _operation_csrf()
    obj = get_object_by_id(obj_id)
    if not obj:
        return jsonify(error="Объект не найден"), 404
    actor_id = get_current_user().id
    with REPAIR_LOCK:
        if obj_id in ACTIVE_REPAIR_THREADS:
            return jsonify(success=False, error='На объекте уже выполняется операция.'), 409
        ACTIVE_REPAIR_THREADS.add(obj_id)
    destination = None
    try:
        try:
            destination = connection_url(obj)
        except DestinationDenied as exc:
            journal(action, 'denied', actor_id=actor_id, object_id=obj_id)
            return jsonify(success=False, error=str(exc)), 403
        journal(action, 'requested', actor_id=actor_id, object_id=obj_id, destination=destination)
        response = equipment_request(obj, 'POST', endpoint, operate=True)
        sent = response.status_code in (200, 302, 303)
        journal(action, 'sent' if sent else 'rejected', actor_id=actor_id, object_id=obj_id, destination=destination)
        invalidate_poll_cache({obj_id})
        return jsonify(success=sent, error=None if sent else 'Команда не подтверждена сервером'), 200 if sent else 502
    except DestinationDenied as exc:
        journal(action, 'denied', actor_id=actor_id, object_id=obj_id, destination=destination)
        return jsonify(success=False, error=str(exc)), 403
    except (httpx.HTTPError, TransportError):
        journal(action, 'unconfirmed', actor_id=actor_id, object_id=obj_id, destination=destination)
        return jsonify(success=False, error='Нет подтверждения от KKM Server'), 502
    finally:
        with REPAIR_LOCK:
            ACTIVE_REPAIR_THREADS.discard(obj_id)


@bluprint_kkm.route('/api/object/<obj_id>/reboot', methods=['POST'])
@login_required
def reboot_kkm_server(obj_id):
    return _manual_command(obj_id, 'manual_reboot', '/RestartKkmservr')


@bluprint_kkm.route('/api/object/<obj_id>/toggle-all', methods=['POST'])
@login_required
def toggle_all_devices(obj_id):
    state = request.args.get("state")
    if state not in ('true', 'false'):
        abort(400)
    return _manual_command(obj_id, 'manual_start' if state == 'true' else 'manual_stop',
                           '/StartUnits' if state == 'true' else '/StopUnits')


def _equipment_rows(obj_id, path):
    obj = get_object_by_id(obj_id)
    if not obj:
        return jsonify(error="Объект не найден"), 404
    try:
        response = equipment_request(obj, 'GET', path)
        if response.status_code == 200:
            rows = [[safe_value(obj, value) for value in row[:50]]
                    for row in parse_html_table(response.text)[:2000]]
            return jsonify(success=True, rows=rows)
        return jsonify(success=False, rows=[], error=f'HTTP {response.status_code}')
    except DestinationDenied as exc:
        return jsonify(success=False, rows=[], error=str(exc)), 403
    except (httpx.HTTPError, TransportError):
        return jsonify(success=False, rows=[], error='Нет ответа от KKM Server'), 502


@bluprint_kkm.route('/api/object/<obj_id>/logs')
@login_required
def get_object_logs(obj_id):
    return _equipment_rows(obj_id, '/Logs/')


@bluprint_kkm.route('/api/object/<obj_id>/history')
@login_required
def get_object_history(obj_id):
    return _equipment_rows(obj_id, '/OperationsHistory/')


# ==================== АВТОРЕМОНТ ЛОГИ ====================

@bluprint_kkm.route('/api/auto-repair/logs', methods=['GET', 'DELETE'])
@login_required
def get_auto_repair_logs():
    if request.method == 'DELETE':
        obj_host = request.args.get("host")
        timestamp = request.args.get("timestamp")
        if bool(obj_host) != bool(timestamp):
            return jsonify(error="Нужны адрес и время записи"), 400
        delete_repair_logs(obj_host=obj_host, timestamp=timestamp)
        return jsonify(success=True)
    return jsonify(load_all_repair_logs())


# ==================== РЕЕСТР ПРОШИВОК ККТ ====================

@bluprint_kkm.route('/api/kkt/firmware')
@login_required
def api_kkt_firmware():
    refresh = request.args.get("refresh", "false").lower() == "true"
    registry = get_kkt_firmware_registry(refresh=refresh)
    return jsonify({"success": True, "count": len(registry), "items": registry})


@bluprint_kkm.route('/api/uptime/periods')
@login_required
def api_uptime_periods():
    periods = [dict(code=key, label=value[0]) for key, value in uptime.PERIODS.items() if key != '14d']
    return jsonify(success=True, periods=periods, default=uptime.DEFAULT_PERIOD)


@bluprint_kkm.route('/api/uptime/summary', defaults={'view': 'summary'})
@bluprint_kkm.route('/api/uptime/bars', defaults={'view': 'bars'})
@bluprint_kkm.route('/api/uptime/detail', defaults={'view': 'detail'})
@login_required
def api_uptime(view):
    default = '14d' if view == 'bars' else uptime.DEFAULT_PERIOD
    period = request.args.get('period')
    if period not in uptime.PERIODS:
        period = default
    oid = request.args.get('obj_id', '').strip()
    if view == 'detail' and not oid:
        return jsonify(success=False, error='obj_id обязателен'), 400
    summary, bars, incidents = uptime.statistics(period)
    if view == 'summary':
        return jsonify(success=True, period=period, objects=summary,
                       generated_at=datetime.now().isoformat(timespec='seconds'))
    if view == 'bars':
        return jsonify(success=True, period=period, bars=bars)
    return jsonify(success=True, period=period, obj_id=oid,
                   bars=bars.get(oid, []), incidents=incidents.get(oid, []))
