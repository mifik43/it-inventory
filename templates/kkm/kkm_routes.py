import json
import os
import queue
import shutil
import httpx
from concurrent.futures import ThreadPoolExecutor
from flask import (Blueprint, render_template, jsonify, request,
                   Response, redirect, url_for, abort)
from templates.base.requirements import (
    login_required, permissions_required, get_current_user,
    get_current_user_permissions,
)
from templates.roles.permissions import Permissions

from templates.kkm.kkm_config import (
    load_objects, save_objects, get_object_by_id, save_server_settings,
    LOG_DIR
)
from templates.kkm.kkm_service import (
    GLOBAL_SETTINGS, SERVER_BUILD_ID, get_cached_or_fetch_status,
    parse_html_table, broadcaster, load_all_repair_logs,
    delete_repair_logs, get_kkt_firmware_registry
)
from templates.kkm.kkm_logger import (
    get_system_logs, clear_system_logs, log_action, unregister_viewer
)

bluprint_kkm = Blueprint(
    'kkm', __name__,
    url_prefix='/kkm',
    template_folder='../templates/kkm',   # путь относительно templates/kkm/
    static_folder='../static/kkm'
)


@bluprint_kkm.before_request
def require_global_kkm_access():
    """The shared KKM registry contains devices belonging to multiple entities."""
    user = get_current_user()
    permissions = get_current_user_permissions()
    if (not user
            or Permissions.organizations_manage_all not in permissions
            or not {Permissions.kkm_read, Permissions.kkm_manage}.intersection(permissions)):
        abort(403)
    if request.method not in ('GET', 'HEAD', 'OPTIONS') and Permissions.kkm_manage not in permissions:
        abort(403)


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

@bluprint_kkm.route('/api/events')
@login_required
def stream_events():
    q = broadcaster.listen()

    def stream():
        try:
            init_msg = json.dumps({"type": "connected", "build_id": SERVER_BUILD_ID})
            yield f"data: {init_msg}\n\n"
            while True:
                try:
                    msg = q.get(timeout=15)
                    yield msg
                except queue.Empty:
                    yield ": keepalive\n\n"
        except (GeneratorExit, Exception):
            pass
        finally:
            broadcaster.remove_listener(q)

    return Response(stream(), mimetype="text/event-stream", headers={
        "Cache-Control": "no-cache",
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
    limit = int(request.args.get("limit", 300))

    logs = get_system_logs(viewer_id=viewer_id, categories=categories, search=search, limit=limit)
    return jsonify({"success": True, "logs": logs, "count": len(logs)})


@bluprint_kkm.route('/api/system/logs/viewer/close', methods=['POST'])
@login_required
def handle_close_viewer():
    data = request.json or {}
    viewer_id = data.get("viewer_id", "")
    if viewer_id:
        unregister_viewer(viewer_id)
    return jsonify({"success": True})


# ==================== ОБЪЕКТЫ ====================

@bluprint_kkm.route('/api/objects/import', methods=['POST'])
@login_required
def import_objects():
    data = request.json
    if not isinstance(data, list):
        return jsonify({"error": "Ожидается массив объектов"}), 400
    save_objects(data)
    log_action(f"Импортирован список из {len(data)} объектов")
    return jsonify({"success": True, "count": len(data)})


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
        data = request.json or {}
        for key in ['poll_interval', 'auto_repair', 'repair_max_attempts',
                    'repair_retry_interval_min', 'repair_cooldown_hours',
                    'repair_target_sber', 'repair_target_atol',
                    'repair_target_printer', 'repair_method']:
            if key in data:
                GLOBAL_SETTINGS[key] = data[key]
        save_server_settings(GLOBAL_SETTINGS)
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
        except Exception:
            return jsonify({"success": True, "note": "Сигнал отправлен"})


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
        try:
            if not obj_host and not timestamp:
                if os.path.exists(LOG_DIR):
                    shutil.rmtree(LOG_DIR)
                os.makedirs(LOG_DIR, exist_ok=True)
                return jsonify({"success": True, "message": "Весь журнал очищен"})
            delete_repair_logs(obj_host=obj_host, timestamp=timestamp)
            return jsonify({"success": True})
        except Exception as e:
            return jsonify({"error": str(e)}), 500
    return jsonify(load_all_repair_logs())


# ==================== РЕЕСТР ПРОШИВОК ККТ ====================

@bluprint_kkm.route('/api/kkt/firmware')
@login_required
def api_kkt_firmware():
    refresh = request.args.get("refresh", "false").lower() == "true"
    registry = get_kkt_firmware_registry(refresh=refresh)
    return jsonify({"success": True, "count": len(registry), "items": registry})

@bluprint_kkm.route('/api/objects', methods=['POST'])
@login_required
def add_object():
    data = request.json or {}
    objects = load_objects()
    new_id = f"obj_{len(objects) + 1:02d}"
    while any(o["id"] == new_id for o in objects):
        new_id = f"obj_{int(new_id.split('_')[1]) + 1:02d}"

    new_obj = {
        "id": new_id,
        "city": data.get("city", "Город"),
        "name": data.get("name", "Площадка"),
        "host": data.get("host", "127.0.0.1"),
        "port": int(data.get("port", 50578)),
        "user": data.get("user", "Admin"),
        "password": data.get("password", ""),
        # --- расширенные поля (используются в реестре ККТ / паспорте) ---
        "legal_entity": data.get("legal_entity", ""),
        "address": data.get("address", ""),
        "atol_subscription": data.get("atol_subscription", ""),
        "kkt_sn_manual": data.get("kkt_sn_manual", ""),
    }
    objects.append(new_obj)
    save_objects(objects)
    log_action(f"Добавлен объект: {new_obj['city']} - {new_obj['name']}")
    return jsonify({"success": True, "object": new_obj})


@bluprint_kkm.route('/api/objects/<obj_id>', methods=['PUT'])
@login_required
def update_object(obj_id):
    data = request.json or {}
    objects = load_objects()
    for obj in objects:
        if obj["id"] == obj_id:
            obj["city"] = data.get("city", obj.get("city", ""))
            obj["name"] = data.get("name", obj.get("name", ""))
            obj["host"] = data.get("host", obj.get("host", ""))
            obj["port"] = int(data.get("port", obj.get("port", 50578)))
            obj["user"] = data.get("user", obj.get("user", "Admin"))
            obj["password"] = data.get("password", obj.get("password", ""))
            for f in ("legal_entity", "address", "atol_subscription", "kkt_sn_manual"):
                if f in data:
                    obj[f] = data[f]
            break
    else:
        return jsonify({"error": "Объект не найден"}), 404
    save_objects(objects)
    log_action(f"Обновлён объект: {obj_id}")
    return jsonify({"success": True})