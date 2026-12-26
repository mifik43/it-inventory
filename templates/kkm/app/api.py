import json
import os
import queue
import shutil
import httpx
from concurrent.futures import ThreadPoolExecutor
from flask import Blueprint, jsonify, request, Response

api_bp = Blueprint("api", __name__, url_prefix="/api")

from app.config import load_objects, save_objects, get_object_by_id, save_server_settings
from app.kkm_service import (
    GLOBAL_SETTINGS, SERVER_BUILD_ID, get_cached_or_fetch_status, 
    parse_html_table, broadcaster, load_all_repair_logs, delete_repair_logs, LOG_DIR
)
from app.logger import get_system_logs, clear_system_logs, log_action, MEMORY_LOGS_WINDOW

# --- SSE РОУТ ЖИВЫХ PUSH-СОБЫТИЙ ДЛЯ БРАУЗЕРОВ ---
@api_bp.route("/events")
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

from app.logger import get_system_logs, clear_system_logs, unregister_viewer

@api_bp.route("/system/logs", methods=["GET", "DELETE"])
def handle_system_logs():
    if request.method == "DELETE":
        clear_system_logs()
        return jsonify({"success": True, "message": "Журнал событий очищен"})

    viewer_id = request.args.get("viewer_id", "").strip()
    categories_param = request.args.get("categories", "")
    categories = [c.strip() for c in categories_param.split(",") if c.strip()] if categories_param else None
    search = request.args.get("search", "").strip() or None
    # FIX-01/FEAT-02: постраничная выдача. limit = размер страницы, offset = смещение
    try:
        limit = int(request.args.get("limit", 100))
    except (TypeError, ValueError):
        limit = 100
    limit = max(1, min(limit, MEMORY_LOGS_WINDOW))

    try:
        offset = int(request.args.get("offset", 0))
    except (TypeError, ValueError):
        offset = 0
    offset = max(0, offset)

    result = get_system_logs(viewer_id=viewer_id, categories=categories, search=search, limit=limit, offset=offset)
    return jsonify({
        "success": True,
        "logs": result["logs"],
        "count": len(result["logs"]),
        "total": result["total"],
        "offset": offset,
        "limit": limit,
        "window": MEMORY_LOGS_WINDOW,
    })

@api_bp.route("/system/logs/viewer/close", methods=["POST"])
def handle_close_viewer():
    data = request.json or {}
    viewer_id = data.get("viewer_id", "")
    if viewer_id:
        unregister_viewer(viewer_id)
    return jsonify({"success": True})

@api_bp.route("/object/<obj_id>/status")
def get_single_status(obj_id):
    obj = get_object_by_id(obj_id)
    if not obj:
        return jsonify({"error": "Объект не найден"}), 404
    
    force = request.args.get("force", "false").lower() == "true"
    if force:
        log_action("Принудительный ручной опрос", f"{obj.get('city')} - {obj.get('name')}")
    return jsonify(get_cached_or_fetch_status(obj, force=force))

@api_bp.route("/status")
def get_all_status():
    objects = load_objects()
    with ThreadPoolExecutor(max_workers=10) as executor:
        results = list(executor.map(get_cached_or_fetch_status, objects))
    return jsonify(results)

@api_bp.route("/objects", methods=["GET"])
def get_objects_list():
    return jsonify(load_objects())

@api_bp.route("/objects", methods=["POST"])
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
        "password": data.get("password", "")
    }
    objects.append(new_obj)
    save_objects(objects)
    log_action(f"Добавлен новый объект: {new_obj['city']} - {new_obj['name']} ({new_obj['host']})")
    return jsonify({"success": True, "object": new_obj})

@api_bp.route("/objects/<obj_id>", methods=["PUT"])
def update_object(obj_id):
    data = request.json or {}
    objects = load_objects()
    found = False
    
    for obj in objects:
        if obj["id"] == obj_id:
            obj["city"] = data.get("city", obj["city"])
            obj["name"] = data.get("name", obj["name"])
            obj["host"] = data.get("host", obj["host"])
            obj["port"] = int(data.get("port", obj["port"]))
            obj["user"] = data.get("user", obj.get("user", "Admin"))
            obj["password"] = data.get("password", obj.get("password", ""))
            found = True
            break
            
    if not found:
        return jsonify({"error": "Объект не найден"}), 404
        
    save_objects(objects)
    log_action(f"Обновлена конфигурация объекта: {obj_id}")
    return jsonify({"success": True})

@api_bp.route("/objects/<obj_id>", methods=["DELETE"])
def delete_object(obj_id):
    objects = load_objects()
    new_objects = [o for o in objects if o["id"] != obj_id]
    if len(new_objects) == len(objects):
        return jsonify({"error": "Объект не найден"}), 404
        
    save_objects(new_objects)
    log_action(f"Удален объект: {obj_id}")
    return jsonify({"success": True})

@api_bp.route("/objects/import", methods=["POST"])
def import_objects():
    data = request.json
    if not isinstance(data, list):
        return jsonify({"error": "Массив объектов ожидается"}), 400
    save_objects(data)
    log_action(f"Импортирован список из {len(data)} объектов")
    return jsonify({"success": True, "count": len(data)})

@api_bp.route("/settings", methods=["GET", "POST"])
def server_settings():
    if request.method == "POST":
        data = request.json or {}
        if "poll_interval" in data:
            GLOBAL_SETTINGS["poll_interval"] = int(data["poll_interval"])
        if "auto_repair" in data:
            GLOBAL_SETTINGS["auto_repair"] = bool(data["auto_repair"])
        if "repair_max_attempts" in data:
            GLOBAL_SETTINGS["repair_max_attempts"] = int(data["repair_max_attempts"])
        if "repair_retry_interval_min" in data:
            GLOBAL_SETTINGS["repair_retry_interval_min"] = int(data["repair_retry_interval_min"])
        if "repair_cooldown_hours" in data:
            GLOBAL_SETTINGS["repair_cooldown_hours"] = int(data["repair_cooldown_hours"])
            
        if "repair_target_sber" in data:
            GLOBAL_SETTINGS["repair_target_sber"] = bool(data["repair_target_sber"])
        if "repair_target_atol" in data:
            GLOBAL_SETTINGS["repair_target_atol"] = bool(data["repair_target_atol"])
        if "repair_target_printer" in data:
            GLOBAL_SETTINGS["repair_target_printer"] = bool(data["repair_target_printer"])
        if "repair_method" in data:
            GLOBAL_SETTINGS["repair_method"] = str(data["repair_method"])

        save_server_settings(GLOBAL_SETTINGS)
        broadcaster.broadcast("settings_updated", GLOBAL_SETTINGS)
        log_action("Глобальные настройки сервера обновлены")
            
    return jsonify(GLOBAL_SETTINGS)

@api_bp.route("/object/<obj_id>/reboot", methods=["POST"])
def reboot_kkm_server(obj_id):
    obj = get_object_by_id(obj_id)
    if not obj:
        return jsonify({"error": "Объект не найден"}), 404

    log_action("Ручной перезапуск KKM Server (/RestartKkmservr)", f"{obj.get('city')} - {obj.get('name')}")
    user = obj.get("user", "Admin")
    password = obj.get("password", "")
    auth = httpx.BasicAuth(user, password) if (user or password) else None
    target_url = f"http://{obj['host']}:{obj['port']}/RestartKkmservr"

    with httpx.Client(timeout=5.0, auth=auth) as client:
        try:
            res = client.post(target_url)
            if res.status_code in [200, 302, 303]:
                return jsonify({"success": True})
            res_get = client.get(target_url)
            return jsonify({"success": res_get.status_code in [200, 302, 303]})
        except Exception:
            return jsonify({"success": True, "note": "Сигнал перезапуска отправлен"})

@api_bp.route("/object/<obj_id>/toggle-all", methods=["POST"])
def toggle_all_devices(obj_id):
    obj = get_object_by_id(obj_id)
    if not obj:
        return jsonify({"error": "Объект не найден"}), 404

    state_str = request.args.get("state", "true").lower()
    state = state_str == "true"
    endpoint = "/StartUnits" if state else "/StopUnits"
    
    log_action(f"Ручное переключение оборудования: {endpoint}", f"{obj.get('city')} - {obj.get('name')}")
    
    user = obj.get("user", "Admin")
    password = obj.get("password", "")
    auth = httpx.BasicAuth(user, password) if (user or password) else None
    target_url = f"http://{obj['host']}:{obj['port']}{endpoint}"

    with httpx.Client(timeout=5.0, auth=auth) as client:
        try:
            res = client.post(target_url)
            if res.status_code in [200, 302, 303]:
                return jsonify({"success": True})
            res_get = client.get(target_url)
            return jsonify({"success": res_get.status_code in [200, 302, 303]})
        except Exception as e:
            return jsonify({"success": False, "error": str(e)}), 500

@api_bp.route("/object/<obj_id>/logs")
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
                rows = parse_html_table(res.text)
                return jsonify({"success": True, "rows": rows})
            return jsonify({"success": False, "rows": [], "error": f"HTTP {res.status_code}"})
    except Exception as e:
        return jsonify({"success": False, "rows": [], "error": str(e)})

@api_bp.route("/object/<obj_id>/history")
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
                rows = parse_html_table(res.text)
                return jsonify({"success": True, "rows": rows})
            return jsonify({"success": False, "rows": [], "error": f"HTTP {res.status_code}"})
    except Exception as e:
        return jsonify({"success": False, "rows": [], "error": str(e)})

@api_bp.route("/auto-repair/logs", methods=["GET", "DELETE"])
def get_auto_repair_logs():
    if request.method == "DELETE":
        obj_host = request.args.get("host")
        timestamp = request.args.get("timestamp")
        
        try:
            if not obj_host and not timestamp:
                if os.path.exists(LOG_DIR):
                    shutil.rmtree(LOG_DIR)
                return jsonify({"success": True, "message": "Весь журнал очищен"})
            else:
                delete_repair_logs(obj_host=obj_host, timestamp=timestamp)
                return jsonify({"success": True})
        except Exception as e:
            return jsonify({"error": str(e)}), 500
            
    return jsonify(load_all_repair_logs())


from app.kkm_service import get_kkt_firmware_registry

@api_bp.route("/kkt/firmware")
def api_kkt_firmware():
    refresh = request.args.get("refresh", "false").lower() == "true"
    registry = get_kkt_firmware_registry(refresh=refresh)
    return jsonify({
        "success": True,
        "count": len(registry),
        "items": registry
    })


# --- FEAT-03: АПТАЙМ ПЛОЩАДОК ---
from app import uptime as uptime_mod

@api_bp.route("/uptime/periods")
def api_uptime_periods():
    return jsonify({
        "success": True,
        "periods": uptime_mod.available_periods(),
        "default": uptime_mod.DEFAULT_PERIOD,
    })

@api_bp.route("/uptime/summary")
def api_uptime_summary():
    period = request.args.get("period", uptime_mod.DEFAULT_PERIOD)
    if period not in uptime_mod.PERIOD_MAP:
        period = uptime_mod.DEFAULT_PERIOD
    data = uptime_mod.summary(period)
    return jsonify({
        "success": True,
        "period": period,
        "generated_at": __import__("datetime").datetime.now().strftime("%Y-%m-%dT%H:%M:%S"),
        "objects": data,
    })

@api_bp.route("/uptime/detail")
def api_uptime_detail():
    obj_id = request.args.get("obj_id", "").strip()
    period = request.args.get("period", uptime_mod.DEFAULT_PERIOD)
    if period not in uptime_mod.PERIOD_MAP:
        period = uptime_mod.DEFAULT_PERIOD
    if not obj_id:
        return jsonify({"success": False, "error": "obj_id обязателен"}), 400
    return jsonify({
        "success": True,
        "obj_id": obj_id,
        "period": period,
        "bars": uptime_mod.bars(obj_id, period),
        "incidents": uptime_mod.incidents(obj_id, period),
    })


@api_bp.route("/uptime/bars")
def api_uptime_all_bars():
    """Мини-бары для ВСЕХ площадок одним запросом (кешируется на бэкенде)."""
    period = request.args.get("period", "14d")
    if period not in uptime_mod.PERIOD_MAP:
        period = "14d"
    return jsonify({
        "success": True,
        "period": period,
        "bars": uptime_mod.all_bars(period),
    })    