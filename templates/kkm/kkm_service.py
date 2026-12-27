import time
import re
import json
import os
import glob
import queue
import threading
import datetime
import hashlib
from concurrent.futures import Future, ThreadPoolExecutor
from flask import current_app, has_app_context
from models import User, db
from templates.base.module_registry import is_module_enabled
from templates.roles.database_roles import read_roles_for_user
from templates.roles.permissions import Permissions as P, Role
from .kkm_networks import DestinationDenied, connection_url, equipment_request, journal
from html.parser import HTMLParser

from templates.kkm.kkm_config import (
    load_objects, get_object_by_id, load_server_settings,
    atomic_save_json, LOG_DIR as KKM_LOG_DIR, DEVICES_CACHE_FILE, BASE_DIR
)
from templates.kkm.kkm_logger import (
    log_action, log_warn, log_repair, log_telemetry
)

from .uptime import record_snapshot
from . import incident_evidence
from templates.monitoring.health_state import kkm_worker

STATUS_CACHE = {}
AUTO_REPAIR_TRACKER = {}

LOG_DIR = os.path.join(KKM_LOG_DIR, "auto_repair")
TRACKER_FILE = os.path.join(KKM_LOG_DIR, "auto_repair_tracker.json")
TOPOLOGY_LOCK = threading.Lock()
MAX_LOGS_BYTES = 50 * 1024 * 1024

SERVER_BUILD_ID = str(int(time.time()))
GLOBAL_SETTINGS = load_server_settings()

REPAIR_LOCK = threading.Lock()
ACTIVE_REPAIR_THREADS = set()

# Shared, bounded process-wide poll capacity across page requests and background cycles.
POLL_LOCK = threading.Lock()
POLL_SLOTS = threading.BoundedSemaphore(10)
POLL_POOL = ThreadPoolExecutor(max_workers=10, thread_name_prefix='kkm-poll')
IN_FLIGHT = {}
FORCE_COOLDOWN = 3
MAX_REPAIR_THREADS = 2

# --- РАБОТА С JSON-КЭШЕМ ТОПОЛОГИИ ОБОРУДОВАНИЯ ---
def load_devices_cache():
    path = DEVICES_CACHE_FILE
    if not os.path.exists(path) and not os.getenv('KKM_DATA_DIR'):
        path = os.path.join(BASE_DIR, 'devices_cache.json')
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_devices_cache(cache_data):
    atomic_save_json(DEVICES_CACHE_FILE, cache_data)

DEVICES_TOPOLOGY_CACHE = load_devices_cache()

# --- ЛОГИРОВАНИЕ АВТОРЕМОНТА ---
def ensure_log_dir():
    if not os.path.exists(LOG_DIR):
        os.makedirs(LOG_DIR, exist_ok=True)

def load_repair_tracker():
    ensure_log_dir()
    if not os.path.exists(TRACKER_FILE):
        return {}
    try:
        with open(TRACKER_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}

def save_repair_tracker(tracker_data):
    ensure_log_dir()
    try:
        with open(TRACKER_FILE, "w", encoding="utf-8") as f:
            json.dump(tracker_data, f, ensure_ascii=False, indent=2)
    except Exception as e:
        log_warn(f"Ошибка сохранения трекера: {e}")

AUTO_REPAIR_TRACKER = load_repair_tracker()

def get_current_month_log_path():
    ensure_log_dir()
    filename = datetime.datetime.now().strftime("auto_repair_%Y_%m.json")
    return os.path.join(LOG_DIR, filename)

def enforce_50mb_limit():
    ensure_log_dir()
    files = sorted(glob.glob(os.path.join(LOG_DIR, "auto_repair_*.json")))
    total_size = sum(os.path.getsize(f) for f in files)

    while total_size > MAX_LOGS_BYTES and files:
        oldest_file = files[0]
        file_size = os.path.getsize(oldest_file)
        if len(files) > 1:
            os.remove(oldest_file)
            files.pop(0)
            total_size -= file_size
        else:
            try:
                with open(oldest_file, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if len(data) > 30:
                    data = data[:len(data) // 2]
                    with open(oldest_file, "w", encoding="utf-8") as f:
                        json.dump(data, f, ensure_ascii=False, indent=2)
                    total_size = os.path.getsize(oldest_file)
                else:
                    break
            except Exception:
                break

def save_repair_log_entry(entry: dict):
    current_file = get_current_month_log_path()
    logs = []
    if os.path.exists(current_file):
        try:
            with open(current_file, "r", encoding="utf-8") as f:
                logs = json.load(f)
        except Exception:
            logs = []

    logs.insert(0, entry)

    try:
        with open(current_file, "w", encoding="utf-8") as f:
            json.dump(logs, f, ensure_ascii=False, indent=2)
        enforce_50mb_limit()
    except Exception as e:
        log_warn(f"Ошибка записи лога авторемонта: {e}")

def load_all_repair_logs():
    ensure_log_dir()
    files = sorted(glob.glob(os.path.join(LOG_DIR, "auto_repair_*.json")), reverse=True)
    all_logs = []
    for f_path in files:
        try:
            with open(f_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, list):
                    for item in data:
                        # Обратная совместимость для старых записей
                        if not item.get("event_type"):
                            res_text = item.get("result", "")
                            if "Самовосстановление" in res_text or "рестарт отменен" in res_text:
                                item["event_type"] = "self_healed"
                            elif item.get("success"):
                                item["event_type"] = "repaired"
                            else:
                                item["event_type"] = "failed"
                        all_logs.append(item)
        except Exception:
            pass
    return all_logs

def delete_repair_logs(obj_host=None, timestamp=None):
    ensure_log_dir()
    files = glob.glob(os.path.join(LOG_DIR, "auto_repair_*.json"))
    for f_path in files:
        try:
            with open(f_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                new_data = [item for item in data if not (
                    (not obj_host or item.get("host") == obj_host) and
                    (not timestamp or item.get("timestamp") == timestamp)
                )]
                if len(new_data) == len(data):
                    continue

                if not new_data:
                    os.remove(f_path)
                else:
                    with open(f_path, "w", encoding="utf-8") as f:
                        json.dump(new_data, f, ensure_ascii=False, indent=2)
        except Exception as e:
            log_warn(f"Ошибка удаления логов: {e}")

# --- BROADCASTER ДЛЯ SSE ---
class EventBroadcaster:
    def __init__(self):
        self.listeners = []

    def listen(self):
        q = queue.Queue(maxsize=20)
        self.listeners.append(q)
        return q

    def broadcast(self, msg_type: str, data: dict):
        msg = f"data: {json.dumps({'type': msg_type, 'data': data}, ensure_ascii=False)}\n\n"
        for q in list(self.listeners):
            try:
                q.put_nowait(msg)
            except queue.Full:
                pass

    def remove_listener(self, q):
        if q in self.listeners:
            self.listeners.remove(q)

broadcaster = EventBroadcaster()

# --- ПАРСЕР HTML ТАБЛИЦ ---
class KkmTableParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.current_row = []
        self.current_cell = []
        self.in_table = False
        self.in_td = False

    def handle_starttag(self, tag, attrs):
        if tag == 'table':
            self.in_table = True
        elif tag == 'tr' and self.in_table:
            self.current_row = []
        elif tag in ('td', 'th') and self.in_table:
            self.in_td = True
            self.current_cell = []

    def handle_endtag(self, tag):
        if tag in ('td', 'th') and self.in_table:
            self.in_td = False
            text = " ".join("".join(self.current_cell).split())
            self.current_row.append(text)
        elif tag == 'tr' and self.in_table:
            if any(self.current_row):
                self.rows.append(self.current_row)
        elif tag == 'table':
            self.in_table = False

    def handle_data(self, data):
        if self.in_td:
            self.current_cell.append(data)

def parse_html_table(html_content: str):
    parser = KkmTableParser()
    parser.feed(html_content)
    return parser.rows

# --- ОПРОС НЕФИСКАЛЬНЫХ УСТРОЙСТВ (СБЕРБАНК / ПРИНТЕРЫ) ---
def fetch_unit_status_html(obj, num_device: int, obj_title: str = ""):
    path = f"/UnitSettings/{num_device}"
    t0 = time.time()
    try:
        res = incident_evidence.read(equipment_request, obj, "GET", path, timeout=3.5)
        elapsed_ms = int((time.time() - t0) * 1000)
        log_telemetry(f"GET /UnitSettings/{num_device} [{res.status_code}, {elapsed_ms}ms]", obj_title)
        
        if res.status_code == 200:
            html_text = res.text
            red_font_match = re.search(r"<font[^>]*color=['\"]?red['\"]?[^>]*>(.*?)</font>", html_text, re.DOTALL | re.IGNORECASE)
            if red_font_match:
                clean_err = re.sub(r'<[^>]+>', '', red_font_match.group(1)).strip()
                if clean_err:
                    if "Статус" in html_text:
                        incident_evidence.valid_reply()
                    return f"ОШИБКА: {clean_err}"

            match_div = re.search(r'Статус\s*:\s*</div>\s*<div[^>]*>(.*?)</div>', html_text, re.DOTALL | re.IGNORECASE)
            if match_div:
                clean_text = re.sub(r'<[^>]+>', '', match_div.group(1)).strip()
                if clean_text:
                    incident_evidence.valid_reply()
                    return clean_text

            match_simple = re.search(r'Статус\s*:\s*([^\r\n<]+)', html_text, re.IGNORECASE)
            if match_simple and match_simple.group(1).strip():
                incident_evidence.valid_reply()
                return match_simple.group(1).strip()
    except Exception as e:
        log_telemetry(f"GET /UnitSettings/{num_device} FAIL: {type(e).__name__}", obj_title)
    return None

# --- ИСПРАВЛЕННЫЙ АВТОРЕМОНТ С 60-СЕКУНДНОЙ ВЕРИФИКАЦИЕЙ ---
def _fingerprint(obj):
    # Cache only the digest, never the clear credentials in cache metadata.
    return hashlib.sha256(json.dumps(obj, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def auto_repair_authority(obj):
    """Check durable explicit authorization, current operator rights and rule."""
    try:
        settings = load_server_settings()
        actor_id = settings.get('auto_repair_actor_id')
        if not settings.get('auto_repair') or type(actor_id) is not int:
            return None
        if not is_module_enabled('kkm'):
            return None
        user = db.session.get(User, actor_id)
        if not user or not user.is_active:
            return None
        perms = Role.get_effective_permissions(read_roles_for_user(actor_id, db=db.session))
        if not {P.kkm_manage, P.kkm_operate, P.organizations_manage_all}.issubset(perms):
            return None
        current = get_object_by_id(obj['id'])
        if current is None or _fingerprint(current) != _fingerprint(obj):
            return None
        connection_url(current, auto=True)
        return actor_id, current, settings
    except Exception:
        # Failure to verify is not authority to reboot equipment.
        return None


def _repair_target_error(data, settings):
    types = {'Эквайринговый терминал': 'repair_target_sber',
             'Фискальный регистратор': 'repair_target_atol',
             'Принтер чеков': 'repair_target_printer'}
    # A missing response cannot prove hardware failure worth auto-restarting.
    return any(d.get('Status') == 2 and settings.get(types.get(d.get('TypeDevice')))
               and d.get('Error') != 'Нет ответа' for d in data.get('devices', []))


def process_auto_repair_logic(obj, first_error_device, first_error_text, is_background_poll=False):
    if not is_background_poll or not has_app_context() or not auto_repair_authority(obj):
        return ''
    app = current_app._get_current_object()
    oid = obj['id']
    with REPAIR_LOCK:
        now = time.time()
        tracker = AUTO_REPAIR_TRACKER.get(oid, {'attempts': 0, 'last_time': 0})
        if tracker.get('in_cooldown') and now - tracker.get('last_time', 0) < GLOBAL_SETTINGS.get('repair_cooldown_hours', 4)*3600:
            return ' | Авторемонт: период ожидания.'
        if tracker.get('in_cooldown'):
            tracker = {'attempts': 0, 'last_time': 0}
        if tracker.get('attempts', 0) and now - tracker.get('last_time', 0) < GLOBAL_SETTINGS.get('repair_retry_interval_min', 5)*60:
            return ' | Авторемонт: ожидание повторной попытки.'
        if oid in ACTIVE_REPAIR_THREADS or len(ACTIVE_REPAIR_THREADS) >= MAX_REPAIR_THREADS:
            return ' | Авторемонт: проверка уже выполняется или заняты рабочие потоки.'
        ACTIVE_REPAIR_THREADS.add(oid)

    def verify_and_repair():
        success = False
        attempted = False
        actor_id = None
        destination = None
        try:
            time.sleep(60)
            with app.app_context():
                authority = auto_repair_authority(obj)
                if authority is None:
                    return
                actor_id, fresh_obj, settings = authority
                # Only one automatic command allowed; stopping/starting all
                # units in two steps can leave equipment stopped on revocation.
                if settings.get('repair_method') != 'reboot_server':
                    return
                pre_check = get_cached_or_fetch_status(fresh_obj, force=True)
                if not pre_check.get('online') or not _repair_target_error(pre_check, settings):
                    return
            with app.app_context():
                authority = auto_repair_authority(obj)
                if authority is None:
                    return
                actor_id, fresh_obj, settings = authority
                if settings.get('repair_method') != 'reboot_server' or not _repair_target_error(pre_check, settings):
                    return
                destination = connection_url(fresh_obj, auto=True)
                # Record the operation before sending it; logging failure blocks it.
                journal('auto_reboot', 'requested', actor_id=actor_id, object_id=oid, destination=destination)
                with REPAIR_LOCK:
                    attempts = min(5, tracker.get('attempts', 0) + 1)
                    max_attempts = max(1, min(5, int(settings.get('repair_max_attempts', 2))))
                    AUTO_REPAIR_TRACKER[oid] = {'attempts': attempts, 'last_time': time.time(),
                                                'in_cooldown': attempts >= max_attempts}
                    save_repair_tracker(AUTO_REPAIR_TRACKER)
                attempted = True
                response = equipment_request(fresh_obj, 'POST', '/RestartKkmservr', auto=True, operate=True)
                success = response.status_code in (200, 302, 303)
                journal('auto_reboot', 'sent' if success else 'rejected', actor_id=actor_id,
                        object_id=oid, destination=destination)
            if success:
                time.sleep(12)
                with app.app_context():
                    authority = auto_repair_authority(obj)
                    if authority is not None:
                        check = get_cached_or_fetch_status(authority[1], force=True)
                        success = check.get('online') is True and not _repair_target_error(check, authority[2])
                        journal('auto_reboot', 'verified' if success else 'unverified', actor_id=actor_id,
                                object_id=oid, destination=destination)
                        if success:
                            with REPAIR_LOCK:
                                AUTO_REPAIR_TRACKER.pop(oid, None)
                                save_repair_tracker(AUTO_REPAIR_TRACKER)
        except Exception:
            if attempted:
                with app.app_context():
                    journal('auto_reboot', 'unconfirmed', actor_id=actor_id, object_id=oid, destination=destination)
            log_warn('Авторемонт не подтверждён', oid)
        finally:
            if attempted:
                save_repair_log_entry({'timestamp': datetime.datetime.now().strftime('%d.%m.%Y %H:%M:%S'),
                    'city': obj.get('city'), 'name': obj.get('name'), 'host': obj.get('host'),
                    'event_type': 'repaired' if success else 'failed', 'success': bool(success),
                    'result': 'Проверено' if success else 'Не подтверждено'})
            with REPAIR_LOCK:
                ACTIVE_REPAIR_THREADS.discard(oid)
            broadcaster.broadcast('repair_finished', {'obj_id': oid})

    broadcaster.broadcast('repair_started', {'obj_id': oid})
    threading.Thread(target=verify_and_repair, daemon=True, name='kkm-repair').start()
    return ' | Запущена проверка перед авторемонтом.'

# --- ИСПРАВЛЕННЫЙ ОПРОС ОБЪЕКТА ---
def safe_value(obj, value):
    if isinstance(value, str):
        for secret in (obj.get('password'), obj.get('user')):
            if isinstance(secret, str) and secret:
                value = value.replace(secret, '[скрыто]')
        return value[:512].replace('\r', ' ').replace('\n', ' ')
    return value if value is None or isinstance(value, (int, float, bool)) else ''


_DEVICE_FIELDS = frozenset('NumDevice NameDevice TypeDevice Status Error OnOff PaperOver OFD_Error SessionNumber SessionState DateTimeKKT BalanceCash FN_DateEnd KktNumber Kkt_SN SerialNumber FnNumber FN_SN Firmware Firmware_Version SoftVersion FFDVersion FFDVersionKKT SessionStart SessionEnd'.split())


def safe_device(obj, dev):
    result = {key: safe_value(obj, value) for key, value in dev.items() if key in _DEVICE_FIELDS}
    for key in ('Error', 'NameDevice', 'TypeDevice'):
        if key in result and not isinstance(result[key], str):
            result[key] = str(result[key] or '')
    return result


def unavailable_status(obj, message, *, blocked=False):
    return dict(id=obj['id'], city=obj.get('city'), name=obj.get('name'), host=obj.get('host'),
                port=obj.get('port'), online=None, devices=[], error=message, blocked=blocked,
                cached=False, in_repair=False)


def check_single_object_sync(obj: dict, is_background_poll: bool = False, force: bool = False):
    obj_id = obj["id"]
    obj_title = f"{obj.get('city')} - {obj.get('name')}"
    broadcaster.broadcast("poll_started", {"obj_id": obj_id})

    user = obj.get("user", "Admin")
    password = obj.get("password", "")
    try:
        connection_url(obj)
    except DestinationDenied as exc:
        return unavailable_status(obj, str(exc), blocked=True)

    cached_topology = DEVICES_TOPOLOGY_CACHE.get(obj_id)
    need_full_scan = force or not cached_topology or not cached_topology.get("devices")

    server_version = safe_value(obj, cached_topology.get("version", "N/A")) if cached_topology else "N/A"
    server_uptime = safe_value(obj, cached_topology.get("uptime", "N/A")) if cached_topology else "N/A"
    raw_devices = cached_topology.get("devices", []) if cached_topology else []
    raw_devices = [safe_device(obj, dev) for dev in raw_devices[:100] if isinstance(dev, dict)] if isinstance(raw_devices, list) else []

    errors = []
    deadline = time.monotonic() + 30

    if need_full_scan:
        try:
            t0 = time.time()
            res_server = incident_evidence.read(equipment_request, obj, 'POST', '/Execute',
                json={"Command": "GetServerData", "User": user, "Password": password})
            elapsed = int((time.time() - t0) * 1000)
            log_telemetry(f"POST GetServerData [{res_server.status_code}, {elapsed}ms]", obj_title)
            
            if res_server.status_code == 200:
                server_reply = res_server.json()
                sdata = server_reply.get("ServerData", {})
                if (isinstance(sdata, dict) and any(key in sdata for key in ("ServerVersion", "ServerUpTime"))
                        and not server_reply.get("Error") and server_reply.get("Status", 0) in (0, "0")):
                    incident_evidence.valid_reply()
                server_version = safe_value(obj, sdata.get("ServerVersion", "N/A"))
                server_uptime = safe_value(obj, sdata.get("ServerUpTime", "N/A"))
        except Exception as e:
            errors.append("Не получены сведения сервера")

        try:
            t0 = time.time()
            res_devices = incident_evidence.read(equipment_request, obj, 'POST', '/Execute',
                json={"Command": "List", "User": user, "Password": password})
            elapsed = int((time.time() - t0) * 1000)
            log_telemetry(f"POST List [{res_devices.status_code}, {elapsed}ms]", obj_title)
            
            if res_devices.status_code == 200:
                listing = res_devices.json()
                if (isinstance(listing, dict) and isinstance(listing.get("ListUnit"), list)
                        and not listing.get("Error") and listing.get("Status", 0) in (0, "0")):
                    incident_evidence.valid_reply()
                candidates = listing.get("ListUnit", [])
                raw_devices = [safe_device(obj, dev) for dev in candidates[:100] if isinstance(dev, dict)] if isinstance(candidates, list) else []
                with TOPOLOGY_LOCK:
                    DEVICES_TOPOLOGY_CACHE[obj_id] = {
                        "version": server_version, "uptime": server_uptime, "devices": raw_devices,
                    }
                    save_devices_cache(DEVICES_TOPOLOGY_CACHE)
        except Exception as e:
            errors.append("Не получен список оборудования")

    active_devices = []
    has_hardware_error = False
    first_error_device = None
    first_error_text = ""
    is_online = False

    target_sber = GLOBAL_SETTINGS.get("repair_target_sber", True)
    target_atol = GLOBAL_SETTINGS.get("repair_target_atol", False)
    target_printer = GLOBAL_SETTINGS.get("repair_target_printer", False)

    for base_dev in raw_devices:
        if time.monotonic() > deadline:
            errors.append("Опрос не завершён: превышено время")
            break
        dev = dict(base_dev)
        num = dev.get("NumDevice")
        dev_name = dev.get("NameDevice", "Устройство")
        dev_type = dev.get("TypeDevice", "Неизвестно")

        if not re.fullmatch(r'[0-9]{1,6}', str(num)):
            continue

        # ВЕТКА 1: АТОЛ
        if dev_type == "Фискальный регистратор":
            t0 = time.time()
            kkt_success = False
            
            try:
                kkt_res = incident_evidence.read(equipment_request, obj, 'POST', '/Execute',
                    json={"Command": "GetDataKKT", "NumDevice": num, "User": user, "Password": password},
                    timeout=5.0)
                elapsed = int((time.time() - t0) * 1000)
                log_telemetry(f"POST GetDataKKT #{num} [{kkt_res.status_code}, {elapsed}ms]", obj_title)

                if kkt_res.status_code == 200:
                    kkt_data = kkt_res.json()
                    if (isinstance(kkt_data, dict) and kkt_data.get("Status") in (0, "0")
                            and not kkt_data.get("Error")):
                        incident_evidence.valid_reply()
                    kkt_status = kkt_data.get("Status", 0)
                    kkt_err = kkt_data.get("Error", "").strip()
                    info = kkt_data.get("Info", {})

                    if kkt_status == 0 and not kkt_err:
                        is_online = True
                        kkt_success = True
                        dev["Status"] = 0
                        dev["Error"] = ""
                        
                        dev["SessionNumber"] = kkt_data.get("SessionNumber")
                        dev["SessionState"] = info.get("SessionState")
                        dev["DateTimeKKT"] = info.get("DateTimeKKT")
                        dev["BalanceCash"] = info.get("BalanceCash", 0) / 100.0
                        dev["FN_DateEnd"] = info.get("FN_DateEnd") or info.get("DateEnd") or base_dev.get("FN_DateEnd") or ""
                        dev["KktNumber"] = info.get("KktNumber") or base_dev.get("KktNumber") or info.get("Kkt_SN") or "—"
                        dev["FnNumber"] = info.get("FnNumber") or base_dev.get("FnNumber") or info.get("FN_SN") or "—"
                        dev["Firmware"] = info.get("Firmware_Version") or base_dev.get("Firmware_Version") or info.get("Firmware") or "—"
                        dev["FFDVersion"] = info.get("FFDVersionKKT") or base_dev.get("FFDVersionKKT") or info.get("FFDVersion") or "—"
                        dev["SessionStart"] = info.get("SessionStart") or info.get("DateOpenSession") or ""
                        dev["SessionEnd"] = info.get("SessionEnd") or info.get("DateCloseSession") or ""

                        if str(info.get("SessionState")) == "3":
                            dev["Status"] = 2
                            dev["Error"] = f"🚨 Смена №{dev.get('SessionNumber', '')} открыта более 24 часов!"
                            log_warn(f"Касса #{num} ({dev_name}): Смена открыта более 24 часов!", obj_title)

                    elif kkt_status != 0 or kkt_err:
                        is_online = True
                        kkt_success = True
                        dev["Status"] = 2
                        dev["Error"] = kkt_err or "Ошибка ККТ"
                        log_warn(f"Сбой ККТ #{num}", obj_title)

            except Exception as e:
                log_telemetry(f"GetDataKKT #{num} FAIL: {type(e).__name__}", obj_title)

            # Контрольный вызов UnitSettings при таймауте
            if not kkt_success:
                fallback_status = fetch_unit_status_html(obj, num, obj_title)
                if fallback_status:
                    is_online = True
                    if fallback_status.lower().startswith("в работе"):
                        dev["Status"] = 0
                        dev["Error"] = ""
                        dev["SessionNumber"] = base_dev.get("SessionNumber", "—")
                        dev["SessionState"] = base_dev.get("SessionState", 2)
                        dev["FN_DateEnd"] = base_dev.get("FN_DateEnd", "")
                        dev["KktNumber"] = base_dev.get("KktNumber", "—")
                        dev["Firmware"] = base_dev.get("Firmware_Version") or base_dev.get("Firmware") or "—"
                    else:
                        dev["Status"] = 2
                        dev["Error"] = fallback_status.replace("ОШИБКА:", "").strip()
                else:
                    dev["Status"] = 2
                    dev["Error"] = "Нет ответа"

        # ВЕТКА 2: СБЕРБАНК И ПРИНТЕРЫ
        else:
            live_status = fetch_unit_status_html(obj, num, obj_title)
            if live_status:
                is_online = True
                if live_status.lower().startswith("в работе"):
                    dev["Status"] = 0
                    dev["Error"] = ""
                else:
                    dev["Status"] = 2
                    dev["Error"] = live_status.replace("ОШИБКА:", "").strip()
                    log_warn(f"Сбой устройства #{num}", obj_title)
            else:
                dev["Status"] = 2
                dev["Error"] = "Нет ответа"

        # Проверка целевого устройства для авторемонта
        if dev.get("Status") == 2:
            is_target = False
            if dev_type == "Эквайринговый терминал" and target_sber:
                is_target = True
            elif dev_type == "Фискальный регистратор" and target_atol:
                is_target = True
            elif dev_type == "Принтер чеков" and target_printer:
                is_target = True

            if is_target:
                has_hardware_error = True
                if not first_error_device:
                    first_error_device = f"{dev_name} (#{num})"
                    first_error_text = dev["Error"]

        active_devices.append(safe_device(obj, dev))

    # ЖЕСТКАЯ ПРОВЕРКА ОНЛАЙНА: Если НИ ОДНО устройство не ответило — хост ОФЛАЙН
    if not is_online or all(d.get("Error") in ["Нет ответа", "Таймаут соединения", "ReadTimeout", "ConnectTimeout"] for d in active_devices):
        is_online = False

    # Сброс трекера ремонта при полном здоровье
    if is_background_poll and is_online and len(active_devices) > 0 and not any(d.get("Status") == 2 for d in active_devices):
        if obj_id in AUTO_REPAIR_TRACKER:
            with REPAIR_LOCK:
                AUTO_REPAIR_TRACKER.pop(obj_id, None)
                save_repair_tracker(AUTO_REPAIR_TRACKER)

    # Запуск авторемонта ТОЛЬКО если хост реально онлайн
    if is_online and has_hardware_error:
        if GLOBAL_SETTINGS.get("auto_repair"):
            repair_note = process_auto_repair_logic(obj, first_error_device, first_error_text, is_background_poll)
            for dev in active_devices:
                if dev.get("Status") == 2 and (target_sber and dev.get("TypeDevice") == "Эквайринговый терминал" or target_atol and dev.get("TypeDevice") == "Фискальный регистратор"):
                    dev["Error"] = str(dev.get("Error", "")) + repair_note
    elif not is_online and is_background_poll:
        log_warn(f"Сервер офлайн ({obj.get('host')}:{obj.get('port')})", obj_title)

    in_repair = bool(obj_id in ACTIVE_REPAIR_THREADS)

    result = {
        "id": obj_id,
        "city": obj["city"],
        "name": obj["name"],
        "host": obj["host"],
        "port": obj["port"],
        "online": is_online,
        "in_repair": in_repair,
        "version": server_version,
        "uptime": server_uptime,
        "devices": active_devices,
        "error": "; ".join(errors) if errors else None
    }

    return result

# --- КЭШ И ВЫДАЧА СТАТУСОВ ---
def invalidate_poll_cache(ids=None):
    with POLL_LOCK:
        if ids is None:
            STATUS_CACHE.clear()
        else:
            for oid in ids:
                STATUS_CACHE.pop(oid, None)
        for oid, flight in IN_FLIGHT.items():
            if ids is None or oid in ids:
                flight['invalidated'] = True


def _record_incident_observation(obj, state, began, finished):
    if has_app_context():
        # Separate transaction: observations must not commit request or poll
        # ORM state; stale/changed registry bindings are rechecked in SQL.
        app = current_app._get_current_object()
        from .incident_automation import record_observation
        with app.app_context():
            try:
                record_observation(obj, state, began, finished)
            except Exception:
                db.session.rollback()
                app.logger.warning('KKM incident observation not saved')


def get_cached_or_fetch_status(obj: dict, force: bool = False, is_background_poll: bool = False):
    oid = obj['id']
    fingerprint = _fingerprint(obj)
    try:
        connection_url(obj)
    except DestinationDenied as exc:
        from templates.availability.service import utcnow
        checked = utcnow()
        _record_incident_observation(obj, 'blocked', checked, checked)
        return unavailable_status(obj, str(exc), blocked=True)
    now = time.time()
    with POLL_LOCK:
        cached = STATUS_CACHE.get(oid)
        ttl = FORCE_COOLDOWN if force else max(FORCE_COOLDOWN, GLOBAL_SETTINGS['poll_interval'])
        if cached and cached.get('fingerprint') == fingerprint and now - cached['timestamp'] < ttl:
            return dict(cached['data'], cached=True)
        flight = IN_FLIGHT.get(oid)
        if flight and (flight['fingerprint'] != fingerprint or flight['invalidated']):
            return unavailable_status(obj, 'Параметры изменились, дождитесь завершения прежнего опроса.')
        if not flight:
            if not POLL_SLOTS.acquire(blocking=False):
                return unavailable_status(obj, 'Опрос уже выполняется. Повторите позже.')
            flight = {'future': Future(), 'invalidated': False, 'fingerprint': fingerprint}
            IN_FLIGHT[oid] = flight
            owner = True
        else:
            owner = False
    if not owner:
        try:
            return dict(flight['future'].result(timeout=90), cached=True)
        except Exception:
            return unavailable_status(obj, 'Опрос ещё не завершён.')
    try:
        from templates.availability.service import utcnow
        measured_from = utcnow()
        with incident_evidence.observe() as evidence:
            data = check_single_object_sync(obj, is_background_poll=is_background_poll, force=force)
        measured_until = utcnow()
        data['cached'] = False
        record_fresh = False
        with POLL_LOCK:
            if not flight['invalidated']:
                STATUS_CACHE[oid] = {'timestamp': time.time(), 'data': data, 'fingerprint': fingerprint}
                if data.get('online') is not None:
                    record_snapshot(obj, data)
                broadcaster.broadcast('status_update', data)
                record_fresh = data.get('online') is not None
        if record_fresh:
            _record_incident_observation(obj, evidence.state, measured_from, measured_until)
        flight['future'].set_result(data)
        return data
    except Exception:
        result = unavailable_status(obj, 'Не удалось выполнить опрос.')
        flight['future'].set_result(result)
        return result
    finally:
        with POLL_LOCK:
            IN_FLIGHT.pop(oid, None)
            POLL_SLOTS.release()


def poll_batch(objects, app, *, force=False, background=False):
    """Bound submission windows, share process-wide concurrency and object flights."""
    def work(obj):
        with app.app_context():
            return get_cached_or_fetch_status(obj, force=force, is_background_poll=background)
    results = []
    for start in range(0, len(objects), 10):
        results.extend(POLL_POOL.map(work, objects[start:start + 10]))
    return results

# --- ПЕРВИЧНЫЙ ОПРОС ---
def run_bulk_initial_poll(app):
    kkm_worker.begin()
    try:
        with app.app_context():
            objects = load_objects()
        log_action(f"Первоначальный опрос всех {len(objects)} объектов (заполнение кэша)...")
        results = poll_batch(objects, app, force=True, background=True)
        log_action("Первоначальный опрос завершен. Топология сохранена в devices_cache.json")
        broadcaster.broadcast("batch_poll_finished", {}) # <--- Добавили сигнал окончания
        kkm_worker.finish(not objects or any(result.get('online') is not None for result in results), count=len(objects))
    except Exception as e:
        kkm_worker.finish(False)
        log_warn(f"Ошибка первоначального опроса: {e}")
        broadcaster.broadcast("batch_poll_finished", {})

POLLER_STARTED = False
POLLER_LOCK = threading.Lock()

def start_background_poller(app):
    global POLLER_STARTED
    if os.environ.get('KKM_POLLER_ENABLED', '').lower() not in ('1', 'true', 'yes'):
        return

    # Запускаем поток только если это основной рабочий процесс (защита от Werkzeug Reloader)
    if os.environ.get("WERKZEUG_RUN_MAIN") == "false":
        return

    with POLLER_LOCK:
        if POLLER_STARTED:
            return
        POLLER_STARTED = True

    def poll_loop():
        if GLOBAL_SETTINGS["poll_interval"] > 0:
            run_bulk_initial_poll(app)
        
        while True:
            interval = GLOBAL_SETTINGS["poll_interval"]
            if interval > 0:
                time.sleep(interval)
                if not GLOBAL_SETTINGS["poll_interval"]:
                    continue
                kkm_worker.begin()
                try:
                    with app.app_context():
                        objects = load_objects()
                    log_action(f"Запущен плановый точечный опрос {len(objects)} объектов...")
                    broadcaster.broadcast("batch_poll_started", {})
                    t0 = time.time()
                    results = poll_batch(objects, app, background=True)
                    elapsed = round(time.time() - t0, 1)
                    log_action(f"Плановый опрос завершен за {elapsed} сек.")
                    broadcaster.broadcast("batch_poll_finished", {}) # <--- Добавили сигнал окончания
                    kkm_worker.finish(not objects or any(result.get('online') is not None for result in results), count=len(objects))
                except Exception as e:
                    kkm_worker.finish(False)
                    log_warn(f"Ошибка фонового опроса: {e}")
            else:
                time.sleep(10)

    t = threading.Thread(target=poll_loop, daemon=True, name="kkm-poller")
    kkm_worker.register(t)
    t.start()

# --- РЕЕСТР ПРОШИВОК И ПАСПОРТ ККТ ---
def get_kkt_firmware_registry(refresh=False):
    objects = load_objects()
    
    if refresh:
        log_action("Запущен принудительный сбор прошивок ККТ со всех объектов...")
        poll_batch(objects, current_app._get_current_object(), force=True)

    cache = load_devices_cache()
    registry = []

    for obj in objects:
        obj_id = obj["id"]
        
        devices = []
        if obj_id in STATUS_CACHE:
            devices = STATUS_CACHE[obj_id].get("data", {}).get("devices", [])
        if not devices:
            devices = cache.get(obj_id, {}).get("devices", [])

        if not devices:
            devices = [{
                "NumDevice": 1,
                "NameDevice": "АТОЛ (Офлайн)",
                "TypeDevice": "Фискальный регистратор",
                "KktNumber": obj.get("kkt_sn_manual", "—"),
                "Firmware": "—",
                "FnNumber": "—",
                "FFDVersion": "—",
                "Status": 2,
                "Error": "Нет связи с хостом"
            }]

        for dev in devices:
            if not isinstance(dev, dict):
                continue
            dev = safe_device(obj, dev)
            dev_type = dev.get("TypeDevice", "")
            if dev_type == "Фискальный регистратор" or "АТОЛ" in str(dev.get("NameDevice", "")):
                
                live_sn = dev.get("KktNumber") or dev.get("Kkt_SN") or dev.get("SerialNumber")
                kkt_sn = live_sn if (live_sn and live_sn != "—") else obj.get("kkt_sn_manual", "—")
                
                fw = dev.get("Firmware") or dev.get("Firmware_Version") or dev.get("SoftVersion") or "—"
                fn_sn = dev.get("FnNumber") or dev.get("FN_SN") or "—"
                ffd = dev.get("FFDVersion") or dev.get("FFDVersionKKT") or "—"

                registry.append({
                    "obj_id": obj_id,
                    "city": obj.get("city"),
                    "name": obj.get("name"),
                    "legal_entity": obj.get("legal_entity", "—"),
                    "address": obj.get("address", "—"),
                    "atol_subscription": obj.get("atol_subscription", "—"),
                    "host": obj.get("host"),
                    "port": obj.get("port"),
                    "num_device": dev.get("NumDevice", 0),
                    "model": dev.get("NameDevice", "АТОЛ"),
                    "kkt_number": kkt_sn,
                    "firmware": fw,
                    "fn_number": fn_sn,
                    "ffd_version": ffd,
                    "status": dev.get("Status", 0),
                    "error": dev.get("Error", "")
                })

    return registry