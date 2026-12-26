import time
import re
import json
import os
import glob
import queue
import threading
import datetime
import httpx
from html.parser import HTMLParser

from app.config import load_objects, load_server_settings, save_server_settings, atomic_save_json
from app.logger import log_action, log_warn, log_repair, log_telemetry

STATUS_CACHE = {}
AUTO_REPAIR_TRACKER = {}

LOG_DIR = os.path.join("logs", "auto_repair")
TRACKER_FILE = os.path.join("logs", "auto_repair_tracker.json")
DEVICES_CACHE_FILE = "devices_cache.json"
MAX_LOGS_BYTES = 50 * 1024 * 1024

SERVER_BUILD_ID = str(int(time.time()))
GLOBAL_SETTINGS = load_server_settings()

REPAIR_LOCK = threading.Lock()
ACTIVE_REPAIR_THREADS = set()

# Единый долгоживущий HTTP-клиент с пулом Keep-Alive соединений
HTTP_CLIENT = httpx.Client(
    timeout=httpx.Timeout(connect=3.5, read=5.0, write=3.5, pool=5.0),
    limits=httpx.Limits(max_keepalive_connections=30, max_connections=60, keepalive_expiry=30.0)
)

# --- РАБОТА С JSON-КЭШЕМ ТОПОЛОГИИ ОБОРУДОВАНИЯ ---
def load_devices_cache():
    if not os.path.exists(DEVICES_CACHE_FILE):
        return {}
    try:
        with open(DEVICES_CACHE_FILE, "r", encoding="utf-8") as f:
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
                if obj_host:
                    new_data = [item for item in data if item.get("host") != obj_host]
                elif timestamp:
                    new_data = [item for item in data if item.get("timestamp") != timestamp]
                else:
                    new_data = []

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
def fetch_unit_status_html(host: str, port: int, num_device: int, auth, obj_title: str = ""):
    url = f"http://{host}:{port}/UnitSettings/{num_device}"
    t0 = time.time()
    try:
        res = HTTP_CLIENT.get(url, auth=auth, timeout=3.5)
        elapsed_ms = int((time.time() - t0) * 1000)
        log_telemetry(f"GET /UnitSettings/{num_device} [{res.status_code}, {elapsed_ms}ms]", obj_title)
        
        if res.status_code == 200:
            html_text = res.text
            red_font_match = re.search(r"<font[^>]*color=['\"]?red['\"]?[^>]*>(.*?)</font>", html_text, re.DOTALL | re.IGNORECASE)
            if red_font_match:
                clean_err = re.sub(r'<[^>]+>', '', red_font_match.group(1)).strip()
                if clean_err:
                    return f"ОШИБКА: {clean_err}"

            match_div = re.search(r'Статус\s*:\s*</div>\s*<div[^>]*>(.*?)</div>', html_text, re.DOTALL | re.IGNORECASE)
            if match_div:
                clean_text = re.sub(r'<[^>]+>', '', match_div.group(1)).strip()
                if clean_text:
                    return clean_text

            match_simple = re.search(r'Статус\s*:\s*([^\r\n<]+)', html_text, re.IGNORECASE)
            if match_simple and match_simple.group(1).strip():
                return match_simple.group(1).strip()
    except Exception as e:
        log_telemetry(f"GET /UnitSettings/{num_device} FAIL: {type(e).__name__}", obj_title)
    return None

# --- ИСПРАВЛЕННЫЙ АВТОРЕМОНТ С 60-СЕКУНДНОЙ ВЕРИФИКАЦИЕЙ ---
def process_auto_repair_logic(obj: dict, first_error_device: str, first_error_text: str, auth, is_background_poll: bool = False):
    obj_id = obj["id"]
    obj_title = f"{obj.get('city')} - {obj.get('name')}"

    now = time.time()
    max_attempts = GLOBAL_SETTINGS.get("repair_max_attempts", 2)
    retry_interval_sec = GLOBAL_SETTINGS.get("repair_retry_interval_min", 5) * 60
    cooldown_sec = GLOBAL_SETTINGS.get("repair_cooldown_hours", 4) * 3600

    tracker = AUTO_REPAIR_TRACKER.get(obj_id, {"attempts": 0, "last_time": 0, "in_cooldown": False})

    # Проверка кулдауна
    if tracker.get("in_cooldown"):
        elapsed = now - tracker.get("last_time", 0)
        if elapsed < cooldown_sec:
            rem_min = int((cooldown_sec - elapsed) // 60) + 1
            return f" | ❌ Авторемонт не помог ({tracker.get('attempts', max_attempts)}/{max_attempts}). Кулдаун {rem_min} мин"
        else:
            tracker = {"attempts": 0, "last_time": 0, "in_cooldown": False}
            AUTO_REPAIR_TRACKER[obj_id] = tracker
            save_repair_tracker(AUTO_REPAIR_TRACKER)

    # Проверка 5-минутной паузы
    if tracker.get("attempts", 0) > 0:
        elapsed = now - tracker.get("last_time", 0)
        if elapsed < retry_interval_sec:
            rem_sec = int(retry_interval_sec - elapsed)
            rem_min = int(rem_sec // 60) + 1
            return f" | ⏳ Ожидание повтора попытки {tracker['attempts'] + 1}/{max_attempts} (через {rem_min} мин)"

    if not is_background_poll:
        if obj_id in ACTIVE_REPAIR_THREADS:
            return " | 🔧 Выполняется верификация/авторемонт..."
        return ""

    with REPAIR_LOCK:
        if obj_id in ACTIVE_REPAIR_THREADS:
            return " | 🔧 Выполняется верификация/авторемонт..."
        ACTIVE_REPAIR_THREADS.add(obj_id)

    broadcaster.broadcast("repair_started", {"obj_id": obj_id})
    timestamp_str = datetime.datetime.now().strftime("%d.%m.%Y %H:%M:%S")
    method = GLOBAL_SETTINGS.get("repair_method", "reboot_server")

    def run_smart_repair_thread():
        try:
            log_repair(f"⏳ [Верификация]: Зафиксирован сбой ({first_error_device}). Ожидание 60 сек для подтверждения...", obj_title)
            time.sleep(60)

            # Контрольный опрос через 60 сек
            log_repair("🔍 [Верификация]: Контрольная проверка кассы...", obj_title)
            pre_check = check_single_object_sync(obj, is_background_poll=False, force=True)
            
            # Если хост выключен — отменяем без накрутки
            if not pre_check.get("online"):
                log_repair("ℹ️ [Отмена]: Хост офлайн. Ремонт отменен.", obj_title)
                return

            target_sber = GLOBAL_SETTINGS.get("repair_target_sber", True)
            target_atol = GLOBAL_SETTINGS.get("repair_target_atol", False)
            target_printer = GLOBAL_SETTINGS.get("repair_target_printer", False)

            still_has_error = False
            for d in pre_check.get("devices", []):
                d_type = d.get("TypeDevice")
                if d.get("Status") == 2:
                    if d_type == "Эквайринговый терминал" and target_sber:
                        still_has_error = True
                    elif d_type == "Фискальный регистратор" and target_atol:
                        still_has_error = True
                    elif d_type == "Принтер чеков" and target_printer:
                        still_has_error = True

            # КАТЕГОРИЯ 3: САМОВОССТАНОВЛЕНИЕ (ПРЕДОТВРАЩЕННЫЙ РЕСТАРТ)
            if not still_has_error:
                with REPAIR_LOCK:
                    AUTO_REPAIR_TRACKER.pop(obj_id, None)
                    save_repair_tracker(AUTO_REPAIR_TRACKER)
                
                log_repair("✅ [Самовосстановление]: Устройство восстановилось само за 60с. Рестарт отменен.", obj_title)
                save_repair_log_entry({
                    "timestamp": timestamp_str,
                    "city": obj.get("city"),
                    "name": obj.get("name"),
                    "host": obj.get("host"),
                    "device": first_error_device,
                    "initial_error": first_error_text,
                    "attempt": f"1/{max_attempts}",
                    "success": True,
                    "event_type": "self_healed",  # <--- КАТЕГОРИЯ: ПРЕДОТВРАЩЕНО
                    "result": "🛡️ Предотвращен лишний рестарт (самовосстановление за 60с)"
                })
                return

            # НАЧИНАЕМ БОЕВОЙ РЕБУТ
            with REPAIR_LOCK:
                curr_att = tracker.get("attempts", 0) + 1
                tracker["attempts"] = curr_att
                tracker["last_time"] = time.time()
                if curr_att >= max_attempts:
                    tracker["in_cooldown"] = True
                AUTO_REPAIR_TRACKER[obj_id] = tracker
                save_repair_tracker(AUTO_REPAIR_TRACKER)

            log_repair(f"🔧 [БОЕВОЙ РЕМОНТ]: Выполнение рестарта (Попытка {curr_att}/{max_attempts}, Метод: {method})...", obj_title)

            if method == "reboot_server":
                try:
                    HTTP_CLIENT.post(f"http://{obj['host']}:{obj['port']}/RestartKkmservr", auth=auth)
                except Exception:
                    pass
                time.sleep(12)
            else:
                log_repair("Остановка портов /StopUnits...", obj_title)
                HTTP_CLIENT.post(f"http://{obj['host']}:{obj['port']}/StopUnits", auth=auth)
                time.sleep(10)
                log_repair("Запуск портов /StartUnits...", obj_title)
                HTTP_CLIENT.post(f"http://{obj['host']}:{obj['port']}/StartUnits", auth=auth)
                time.sleep(5)

            fresh = check_single_object_sync(obj, is_background_poll=False, force=True)
            is_recovered = (
                fresh.get("online") == True and 
                len(fresh.get("devices", [])) > 0 and 
                not any(d.get("Status") == 2 for d in fresh.get("devices", []))
            )

            # КАТЕГОРИЯ 1: УСПЕШНО ПОЧИНЕНО
            if is_recovered:
                with REPAIR_LOCK:
                    AUTO_REPAIR_TRACKER.pop(obj_id, None)
                    save_repair_tracker(AUTO_REPAIR_TRACKER)
                res_msg = f"✅ Успешно восстановлено после рестарта (попытка {curr_att}/{max_attempts})"
                event_type = "repaired"  # <--- КАТЕГОРИЯ: РЕАЛЬНО ПОЧИНЕНО
            
            # КАТЕГОРИЯ 2: СБОЙ, РЕСТАРТ НЕ ПОМОГ
            else:
                event_type = "failed"    # <--- КАТЕГОРИЯ: АППАРАТНЫЙ СБОЙ
                if tracker.get("in_cooldown"):
                    res_msg = f"❌ Не помогло после {curr_att} попыток. Включен кулдаун {GLOBAL_SETTINGS.get('repair_cooldown_hours', 4)} ч."
                else:
                    res_msg = f"❌ Попытка {curr_att}/{max_attempts} не помогла. Повтор через {GLOBAL_SETTINGS.get('repair_retry_interval_min', 5)} мин."

            save_repair_log_entry({
                "timestamp": timestamp_str,
                "city": obj.get("city"),
                "name": obj.get("name"),
                "host": obj.get("host"),
                "device": first_error_device,
                "initial_error": first_error_text,
                "attempt": f"{curr_att}/{max_attempts}",
                "success": is_recovered,
                "event_type": event_type,
                "result": res_msg
            })
            log_repair(f"Итог: {res_msg}", obj_title)

        except Exception as ex:
            log_warn(f"Исключение авторемонта: {ex}", obj_title)
        finally:
            with REPAIR_LOCK:
                ACTIVE_REPAIR_THREADS.discard(obj_id)
            broadcaster.broadcast("repair_finished", {"obj_id": obj_id})
            get_cached_or_fetch_status(obj, force=True, is_background_poll=False)

    threading.Thread(target=run_smart_repair_thread, daemon=True).start()
    return f" | ⏳ Запущена 60с верификация (Попытка {tracker.get('attempts', 0) + 1}/{max_attempts})"

# --- ИСПРАВЛЕННЫЙ ОПРОС ОБЪЕКТА ---
def check_single_object_sync(obj: dict, is_background_poll: bool = False, force: bool = False):
    obj_id = obj["id"]
    obj_title = f"{obj.get('city')} - {obj.get('name')}"
    broadcaster.broadcast("poll_started", {"obj_id": obj_id})

    url = f"http://{obj['host']}:{obj['port']}/Execute"
    user = obj.get("user", "Admin")
    password = obj.get("password", "")
    headers = {"Content-Type": "application/json; charset=UTF-8"}
    auth = httpx.BasicAuth(user, password) if (user or password) else None

    cached_topology = DEVICES_TOPOLOGY_CACHE.get(obj_id)
    need_full_scan = force or not cached_topology

    server_version = cached_topology.get("version", "N/A") if cached_topology else "N/A"
    server_uptime = cached_topology.get("uptime", "N/A") if cached_topology else "N/A"
    raw_devices = cached_topology.get("devices", []) if cached_topology else []

    errors = []

    if need_full_scan:
        try:
            t0 = time.time()
            res_server = HTTP_CLIENT.post(
                url, json={"Command": "GetServerData", "User": user, "Password": password}, headers=headers, auth=auth
            )
            elapsed = int((time.time() - t0) * 1000)
            log_telemetry(f"POST GetServerData [{res_server.status_code}, {elapsed}ms]", obj_title)
            
            if res_server.status_code == 200:
                sdata = res_server.json().get("ServerData", {})
                server_version = sdata.get("ServerVersion", "N/A")
                server_uptime = sdata.get("ServerUpTime", "N/A")
        except Exception as e:
            errors.append(f"ServerData: {str(e)}")

        try:
            t0 = time.time()
            res_devices = HTTP_CLIENT.post(
                url, json={"Command": "List", "User": user, "Password": password}, headers=headers, auth=auth
            )
            elapsed = int((time.time() - t0) * 1000)
            log_telemetry(f"POST List [{res_devices.status_code}, {elapsed}ms]", obj_title)
            
            if res_devices.status_code == 200:
                raw_devices = res_devices.json().get("ListUnit", [])
                DEVICES_TOPOLOGY_CACHE[obj_id] = {
                    "version": server_version,
                    "uptime": server_uptime,
                    "devices": raw_devices
                }
                save_devices_cache(DEVICES_TOPOLOGY_CACHE)
        except Exception as e:
            errors.append(f"List: {str(e)}")

    active_devices = []
    has_hardware_error = False
    first_error_device = None
    first_error_text = ""
    is_online = False

    target_sber = GLOBAL_SETTINGS.get("repair_target_sber", True)
    target_atol = GLOBAL_SETTINGS.get("repair_target_atol", False)
    target_printer = GLOBAL_SETTINGS.get("repair_target_printer", False)

    for base_dev in raw_devices:
        dev = dict(base_dev)
        num = dev.get("NumDevice")
        dev_name = dev.get("NameDevice", "Устройство")
        dev_type = dev.get("TypeDevice", "Неизвестно")

        if num is None:
            continue

        # ВЕТКА 1: АТОЛ
        if dev_type == "Фискальный регистратор":
            t0 = time.time()
            kkt_success = False
            
            try:
                kkt_res = HTTP_CLIENT.post(
                    url,
                    json={"Command": "GetDataKKT", "NumDevice": num, "User": user, "Password": password},
                    headers=headers,
                    auth=auth,
                    timeout=5.0
                )
                elapsed = int((time.time() - t0) * 1000)
                log_telemetry(f"POST GetDataKKT #{num} [{kkt_res.status_code}, {elapsed}ms]", obj_title)

                if kkt_res.status_code == 200:
                    kkt_data = kkt_res.json()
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
                        log_warn(f"Сбой ККТ #{num} ({dev_name}): {dev['Error']}", obj_title)

            except Exception as e:
                log_telemetry(f"GetDataKKT #{num} FAIL: {type(e).__name__}", obj_title)

            # Контрольный вызов UnitSettings при таймауте
            if not kkt_success:
                fallback_status = fetch_unit_status_html(obj['host'], obj['port'], num, auth, obj_title)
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
            live_status = fetch_unit_status_html(obj['host'], obj['port'], num, auth, obj_title)
            if live_status:
                is_online = True
                if live_status.lower().startswith("в работе"):
                    dev["Status"] = 0
                    dev["Error"] = ""
                else:
                    dev["Status"] = 2
                    dev["Error"] = live_status.replace("ОШИБКА:", "").strip()
                    log_warn(f"Сбой устройства #{num} ({dev_name}): {dev['Error']}", obj_title)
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

        active_devices.append(dev)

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
            repair_note = process_auto_repair_logic(obj, first_error_device, first_error_text, auth, is_background_poll)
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

    # FEAT-03: фиксируем точку аптайма (append в logs/uptime/YYYY-MM.csv)
    try:
        from app.uptime import record_snapshot
        record_snapshot(obj, result)
    except Exception:
        pass

    return result

# --- КЭШ И ВЫДАЧА СТАТУСОВ ---
def get_cached_or_fetch_status(obj: dict, force: bool = False, is_background_poll: bool = False):
    obj_id = obj["id"]
    now = time.time()

    if not force and obj_id in STATUS_CACHE:
        cached = STATUS_CACHE[obj_id]
        if (now - cached["timestamp"]) < GLOBAL_SETTINGS["poll_interval"]:
            res = dict(cached["data"])
            res["cached"] = True
            return res

    fresh_data = check_single_object_sync(obj, is_background_poll=is_background_poll, force=force)
    fresh_data["cached"] = False
    STATUS_CACHE[obj_id] = {
        "timestamp": now,
        "data": fresh_data
    }

    broadcaster.broadcast("status_update", fresh_data)
    return fresh_data

# --- ПЕРВИЧНЫЙ ОПРОС ---
def run_bulk_initial_poll():
    try:
        objects = load_objects()
        log_action(f"Первоначальный опрос всех {len(objects)} объектов (заполнение кэша)...")
        from concurrent.futures import ThreadPoolExecutor
        with ThreadPoolExecutor(max_workers=10) as executor:
            list(executor.map(lambda o: get_cached_or_fetch_status(o, force=True, is_background_poll=True), objects))
        log_action("Первоначальный опрос завершен. Топология сохранена в devices_cache.json")
        broadcaster.broadcast("batch_poll_finished", {}) # <--- Добавили сигнал окончания
    except Exception as e:
        log_warn(f"Ошибка первоначального опроса: {e}")
        broadcaster.broadcast("batch_poll_finished", {})

POLLER_STARTED = False

def start_background_poller():
    global POLLER_STARTED
    if POLLER_STARTED:
        return

    # Запускаем поток только если это основной рабочий процесс (защита от Werkzeug Reloader)
    if os.environ.get("WERKZEUG_RUN_MAIN") == "false":
        return

    POLLER_STARTED = True

    def poll_loop():
        run_bulk_initial_poll()
        
        while True:
            interval = GLOBAL_SETTINGS["poll_interval"]
            if interval > 0:
                time.sleep(interval)
                try:
                    objects = load_objects()
                    log_action(f"Запущен плановый точечный опрос {len(objects)} объектов...")
                    broadcaster.broadcast("batch_poll_started", {})
                    from concurrent.futures import ThreadPoolExecutor
                    t0 = time.time()
                    with ThreadPoolExecutor(max_workers=10) as executor:
                        list(executor.map(lambda o: get_cached_or_fetch_status(o, force=False, is_background_poll=True), objects))
                    elapsed = round(time.time() - t0, 1)
                    log_action(f"Плановый опрос завершен за {elapsed} сек.")
                    broadcaster.broadcast("batch_poll_finished", {}) # <--- Добавили сигнал окончания
                except Exception as e:
                    log_warn(f"Ошибка фонового опроса: {e}")
            else:
                time.sleep(10)

    t = threading.Thread(target=poll_loop, daemon=True)
    t.start()

#start_background_poller()

# --- РЕЕСТР ПРОШИВОК И ПАСПОРТ ККТ ---
def get_kkt_firmware_registry(refresh=False):
    objects = load_objects()
    
    if refresh:
        from concurrent.futures import ThreadPoolExecutor
        log_action("Запущен принудительный сбор прошивок ККТ со всех объектов...")
        with ThreadPoolExecutor(max_workers=10) as executor:
            list(executor.map(lambda o: get_cached_or_fetch_status(o, force=True, is_background_poll=False), objects))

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