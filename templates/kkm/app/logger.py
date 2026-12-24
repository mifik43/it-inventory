import os
import time
import re
import threading
from collections import deque
from logging.handlers import RotatingFileHandler
import logging

LOG_DIR = "logs"
SYSTEM_LOG_FILE = os.path.join(LOG_DIR, "system.log")
MAX_BYTES = 50 * 1024 * 1024  # 50 МБ
BACKUP_COUNT = 2

LOG_LOCK = threading.Lock()
MEMORY_LOGS_WINDOW = 20000  # максимум строк, поднимаемых с диска в ОЗУ за раз
MEMORY_LOGS = deque(maxlen=MEMORY_LOGS_WINDOW)

# Сессии активных админов {viewer_id: last_heartbeat_timestamp}
VIEWERS_LOCK = threading.Lock()
ACTIVE_VIEWERS = {}
VIEWER_TTL_SEC = 25  # Если админ не опрашивал 25 сек (закрыл вкладку), выгружаем

os.makedirs(LOG_DIR, exist_ok=True)

# Настройка записи в файл (50 МБ)
file_handler = RotatingFileHandler(
    SYSTEM_LOG_FILE,
    maxBytes=MAX_BYTES,
    backupCount=BACKUP_COUNT,
    encoding="utf-8"
)
file_formatter = logging.Formatter(
    fmt="[%(asctime)s] [%(levelname)-7s] [%(category)-9s] %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S"
)
file_handler.setFormatter(file_formatter)

logger_instance = logging.getLogger("kkm_central")
logger_instance.setLevel(logging.DEBUG)
logger_instance.addHandler(file_handler)
logger_instance.propagate = False

# ANSI цвета для терминала
COLORS = {
    "ACTION": "\033[94m",
    "WARN": "\033[93m",
    "ERROR": "\033[91m",
    "REPAIR": "\033[95m",
    "TELEMETRY": "\033[90m",
    "RESET": "\033[0m",
    "BOLD": "\033[1m"
}

# --- ПОДГРУЗКА И ВЫГРУЗКА ИЗ ПАМЯТИ ---

def _log_rotation_files():
    """Список файлов лога от свежего к старому: system.log, system.log.1, ... .N"""
    files = [SYSTEM_LOG_FILE]
    for i in range(1, BACKUP_COUNT + 1):
        files.append(f"{SYSTEM_LOG_FILE}.{i}")
    return [p for p in files if os.path.exists(p)]


def _tail_lines(path, max_lines):
    """Потоково читает последние max_lines строк файла (без загрузки всего файла в память)"""
    tail = deque(maxlen=max_lines)
    with open(path, "r", encoding="utf-8", errors="ignore") as f:
        for line in f:
            tail.append(line)
    return list(tail)


def load_logs_from_disk():
    """Поднимает последние MEMORY_LOGS_WINDOW строк из цепочки ротаций (system.log + .1 + .2) в ОЗУ"""
    files = _log_rotation_files()
    if not files:
        return
    try:
        # Берём строки от самых свежих к старым, пока не наберём окно
        collected = []
        for path in files:
            need = MEMORY_LOGS_WINDOW - len(collected)
            if need <= 0:
                break
            chunk = _tail_lines(path, need)
            # chunk идёт от старых к новым внутри файла; вставляем перед уже собранным
            collected = chunk + collected

        lines = collected
        
        pattern = re.compile(r"^\[(.*?)\]\s+\[(.*?)\]\s+\[(.*?)\]\s+(.*)$")
        loaded_items = []
        
        for i, line in enumerate(lines):
            match = pattern.match(line.strip())
            if match:
                dt_str, level_str, cat_str, msg_str = match.groups()
                time_only = dt_str.split(" ")[-1] if " " in dt_str else dt_str
                
                obj_title = ""
                clean_msg = msg_str
                if msg_str.startswith("[") and "]" in msg_str:
                    parts = msg_str.split("]", 1)
                    obj_title = parts[0][1:]
                    clean_msg = parts[1].strip()

                loaded_items.append({
                    "id": f"hist_{i}_{int(time.time())}",
                    "time": time_only,
                    "datetime": dt_str,
                    "cat": cat_str.strip().upper(),
                    "obj": obj_title,
                    "msg": clean_msg,
                    "level": level_str.strip().upper()
                })
        
        with LOG_LOCK:
            MEMORY_LOGS.clear()
            MEMORY_LOGS.extend(loaded_items)
            
    except Exception as e:
        print(f"⚠️ Ошибка подгрузки логов: {e}")

def cleanup_stale_viewers():
    """Очищает зависшие сессии (если закрыли вкладку) и выгружает память"""
    with VIEWERS_LOCK:
        now = time.time()
        expired = [vid for vid, ts in ACTIVE_VIEWERS.items() if now - ts > VIEWER_TTL_SEC]
        for vid in expired:
            del ACTIVE_VIEWERS[vid]
        
        if not ACTIVE_VIEWERS:
            with LOG_LOCK:
                if len(MEMORY_LOGS) > 0:
                    MEMORY_LOGS.clear()

def register_viewer(viewer_id: str):
    """Регистрирует активного зрителя модалки"""
    if not viewer_id:
        return
    with VIEWERS_LOCK:
        was_empty = len(ACTIVE_VIEWERS) == 0
        ACTIVE_VIEWERS[viewer_id] = time.time()
        
        # Если это первый админ — загружаем историю с диска
        if was_empty:
            load_logs_from_disk()

def unregister_viewer(viewer_id: str):
    """Снимает зрителя при закрытии модалки"""
    with VIEWERS_LOCK:
        if viewer_id in ACTIVE_VIEWERS:
            del ACTIVE_VIEWERS[viewer_id]
        
        # Если зрителей больше нет — выгружаем логи из ОЗУ
        if not ACTIVE_VIEWERS:
            with LOG_LOCK:
                MEMORY_LOGS.clear()

def has_active_viewers():
    cleanup_stale_viewers()
    with VIEWERS_LOCK:
        return len(ACTIVE_VIEWERS) > 0

# --- ЛОГИРОВАНИЕ СОБЫТИЙ ---

def log_event(category: str, message: str, obj_title: str = "", level: str = "INFO"):
    now = time.strftime("%H:%M:%S")
    full_date = time.strftime("%Y-%m-%d %H:%M:%S")
    formatted_msg = f"[{obj_title}] {message}" if obj_title else message
    
    # 1. Запись в файл (50 МБ)
    extra_data = {"category": category.upper()}
    if level == "WARNING" or category == "WARN":
        logger_instance.warning(formatted_msg, extra=extra_data)
    elif level == "ERROR" or category == "ERROR":
        logger_instance.error(formatted_msg, extra=extra_data)
    elif category == "TELEMETRY":
        logger_instance.debug(formatted_msg, extra=extra_data)
    else:
        logger_instance.info(formatted_msg, extra=extra_data)

    # 2. Пишем в ОЗУ ТОЛЬКО если кто-то из админов сейчас смотрит журнал
    if has_active_viewers():
        log_item = {
            "id": f"{int(time.time()*1000)}_{len(MEMORY_LOGS)}",
            "time": now,
            "datetime": full_date,
            "cat": category.upper(),
            "obj": obj_title,
            "msg": message,
            "level": level.upper()
        }
        with LOG_LOCK:
            MEMORY_LOGS.append(log_item)

    # 3. Вывод в терминал VSCode
    color = COLORS.get(category.upper(), COLORS["RESET"])
    reset = COLORS["RESET"]
    bold = COLORS["BOLD"]
    
    if category.upper() == "TELEMETRY":
        pass
    elif category.upper() in ["WARN", "ERROR"]:
        print(f"{color}{bold}[{now}] [{category.upper():<5}] ⚠️ {formatted_msg}{reset}")
    elif category.upper() == "REPAIR":
        print(f"{color}[{now}] [REPAIR] 🔧 {formatted_msg}{reset}")
    else:
        print(f"{color}[{now}] [ACTION] 🔄 {formatted_msg}{reset}")

def log_action(msg: str, obj: str = ""):
    log_event("ACTION", msg, obj, "INFO")

def log_warn(msg: str, obj: str = ""):
    log_event("WARN", msg, obj, "WARNING")

def log_error(msg: str, obj: str = ""):
    log_event("WARN", msg, obj, "ERROR")

def log_repair(msg: str, obj: str = ""):
    log_event("REPAIR", msg, obj, "INFO")

def log_telemetry(msg: str, obj: str = ""):
    log_event("TELEMETRY", msg, obj, "DEBUG")

def get_system_logs(viewer_id: str = "", categories=None, search=None, limit=500, offset=0):
    """Возвращает страницу логов (новые сверху) + общее число совпадений.
    Результат: {"logs": [...], "total": N}."""
    if viewer_id:
        register_viewer(viewer_id)

    with LOG_LOCK:
        logs = list(MEMORY_LOGS)

    if categories:
        cat_set = set(c.upper() for c in categories)
        logs = [l for l in logs if l["cat"] in cat_set or (l["cat"] == "ERROR" and "WARN" in cat_set)]

    if search:
        s = search.lower()
        logs = [l for l in logs if s in l["msg"].lower() or s in l["obj"].lower()]

    # САМЫЕ ПОСЛЕДНИЕ НАВЕРХУ (Новые в начале списка)
    logs.reverse()
    total = len(logs)

    # Срез страницы
    try:
        offset = max(0, int(offset))
    except (TypeError, ValueError):
        offset = 0
    try:
        limit = max(1, int(limit))
    except (TypeError, ValueError):
        limit = 100

    page = logs[offset:offset + limit]
    return {"logs": page, "total": total}


def clear_system_logs():
    with LOG_LOCK:
        MEMORY_LOGS.clear()
    try:
        with open(SYSTEM_LOG_FILE, "w", encoding="utf-8") as f:
            f.truncate(0)
    except Exception:
        pass