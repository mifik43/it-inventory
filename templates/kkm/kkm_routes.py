import json
import queue
import re
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from hmac import compare_digest

import httpx
from flask import (Blueprint, render_template, jsonify, request,
                   Response, abort, current_app, session)
from templates.base.requirements import (
    login_required, get_current_user,
    get_current_user_permissions,
)
from models import User, db
from templates.auth.login_sessions import session_valid
from templates.auth.session_security import credential_stamp
from templates.base.module_registry import is_module_enabled
from templates.roles.database_roles import read_roles_for_user
from templates.roles.permissions import Permissions, Role

from . import uptime
from templates.kkm.kkm_config import (
    load_objects, edit_objects, get_object_by_id, save_server_settings, RegistryError, registry_status,
)
from templates.kkm.kkm_service import (
    STATUS_CACHE, DEVICES_TOPOLOGY_CACHE, TOPOLOGY_LOCK, save_devices_cache,
    GLOBAL_SETTINGS, SERVER_BUILD_ID, get_cached_or_fetch_status,
    parse_html_table, broadcaster, load_all_repair_logs,
    delete_repair_logs, get_kkt_firmware_registry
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


@bluprint_kkm.errorhandler(RegistryError)
def registry_unavailable(_error):
    current_app.logger.warning('KKM registry is unavailable; verify the database, legacy file and vault key')
    return jsonify(error='Реестр ККМ недоступен. Проверьте состояние базы данных и ключ хранилища.'), 503


@bluprint_kkm.context_processor
def kkm_permissions():
    return {'can_manage_kkm': Permissions.kkm_manage in get_current_user_permissions()}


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


# ==================== ОБЪЕКТЫ ====================

_FIELDS = ('id', 'city', 'name', 'host', 'port', 'user', 'legal_entity', 'address',
           'atol_subscription', 'kkt_sn_manual')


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
    if old and (obj['host'], obj['port']) != (old['host'], old['port']):
        obj.pop('password', None)
    if 'password' in data:
        obj['password'] = data['password']
    if not all(isinstance(value, str) for key, value in obj.items() if key != 'port'):
        abort(400)
    return obj


def _invalidate_objects(ids):
    with TOPOLOGY_LOCK:
        for oid in ids:
            STATUS_CACHE.pop(oid, None)
            DEVICES_TOPOLOGY_CACHE.pop(oid, None)
        save_devices_cache(DEVICES_TOPOLOGY_CACHE)


@bluprint_kkm.route('/api/objects')
@login_required
def get_objects_list():
    response = jsonify([_public_object(obj) for obj in load_objects()])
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
            if prev and all(obj[k] == prev.get(k) for k in ('host', 'port', 'user')):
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
    objects = load_objects()
    with ThreadPoolExecutor(max_workers=10) as executor:
        results = list(executor.map(get_cached_or_fetch_status, objects))
    return jsonify(results)


# ==================== НАСТРОЙКИ ====================

@bluprint_kkm.route('/api/settings', methods=['GET', 'POST'])
@login_required
def server_settings():
    if request.method == 'POST':
        data = request.json
        if not isinstance(data, dict):
            abort(400)
        updated = GLOBAL_SETTINGS.copy()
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
            if data['repair_method'] not in ('reboot_server', 'toggle_units'):
                abort(400)
            updated['repair_method'] = data['repair_method']
        save_server_settings(updated)
        GLOBAL_SETTINGS.update(updated)
        broadcaster.broadcast("settings_updated", GLOBAL_SETTINGS)
        log_action("Обновлены настройки KKM-сервера")
    return jsonify(GLOBAL_SETTINGS)


# ==================== КОМАНДЫ ====================

@bluprint_kkm.route('/api/object/<obj_id>/reboot', methods=['POST'])
@login_required
def reboot_kkm_server(obj_id):
    obj = get_object_by_id(obj_id)
    if not obj:
        return jsonify({"error": "Объект не найден"}), 404
    log_action("Ручной рестарт KKM Server", f"{obj.get('city')} - {obj.get('name')}")
    user = obj.get("user", "Admin")
    password = obj.get("password", "")
    auth = httpx.BasicAuth(user, password) if (user or password) else None
    url = f"http://{obj['host']}:{obj['port']}/RestartKkmservr"
    with httpx.Client(timeout=5.0, auth=auth) as client:
        try:
            res = client.post(url)
            if res.status_code in [200, 302, 303]:
                return jsonify({"success": True})
            res_get = client.get(url)
            return jsonify({"success": res_get.status_code in [200, 302, 303]})
        except httpx.HTTPError:
            return jsonify(success=False, error="Нет подтверждения от KKM Server"), 502


@bluprint_kkm.route('/api/object/<obj_id>/toggle-all', methods=['POST'])
@login_required
def toggle_all_devices(obj_id):
    obj = get_object_by_id(obj_id)
    if not obj:
        return jsonify({"error": "Объект не найден"}), 404
    state = request.args.get("state", "true").lower() == "true"
    endpoint = "/StartUnits" if state else "/StopUnits"
    log_action(f"Переключение оборудования: {endpoint}", f"{obj.get('city')} - {obj.get('name')}")
    user = obj.get("user", "Admin")
    password = obj.get("password", "")
    auth = httpx.BasicAuth(user, password) if (user or password) else None
    url = f"http://{obj['host']}:{obj['port']}{endpoint}"
    with httpx.Client(timeout=5.0, auth=auth) as client:
        try:
            res = client.post(url)
            if res.status_code in [200, 302, 303]:
                return jsonify({"success": True})
            res_get = client.get(url)
            return jsonify({"success": res_get.status_code in [200, 302, 303]})
        except Exception as e:
            return jsonify({"success": False, "error": str(e)}), 500


@bluprint_kkm.route('/api/object/<obj_id>/logs')
@login_required
def get_object_logs(obj_id):
    obj = get_object_by_id(obj_id)
    if not obj:
        return jsonify({"error": "Объект не найден"}), 404
    user = obj.get("user", "Admin")
    password = obj.get("password", "")
    auth = httpx.BasicAuth(user, password) if (user or password) else None
    url = f"http://{obj['host']}:{obj['port']}/Logs/"
    try:
        with httpx.Client(timeout=5.0, auth=auth) as client:
            res = client.get(url)
            if res.status_code == 200:
                return jsonify({"success": True, "rows": parse_html_table(res.text)})
            return jsonify({"success": False, "rows": [], "error": f"HTTP {res.status_code}"})
    except Exception as e:
        return jsonify({"success": False, "rows": [], "error": str(e)})


@bluprint_kkm.route('/api/object/<obj_id>/history')
@login_required
def get_object_history(obj_id):
    obj = get_object_by_id(obj_id)
    if not obj:
        return jsonify({"error": "Объект не найден"}), 404
    user = obj.get("user", "Admin")
    password = obj.get("password", "")
    auth = httpx.BasicAuth(user, password) if (user or password) else None
    url = f"http://{obj['host']}:{obj['port']}/OperationsHistory/"
    try:
        with httpx.Client(timeout=5.0, auth=auth) as client:
            res = client.get(url)
            if res.status_code == 200:
                return jsonify({"success": True, "rows": parse_html_table(res.text)})
            return jsonify({"success": False, "rows": [], "error": f"HTTP {res.status_code}"})
    except Exception as e:
        return jsonify({"success": False, "rows": [], "error": str(e)})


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
