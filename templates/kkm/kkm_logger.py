import os
import time
import re
import threading
from collections import deque
from logging.handlers import RotatingFileHandler
import logging

from .kkm_config import LOG_DIR

SYSTEM_LOG_FILE = os.path.join(LOG_DIR, "kkm_system.log")
MAX_BYTES = 50 * 1024 * 1024
BACKUP_COUNT = 2

LOG_LOCK = threading.Lock()
MEMORY_LOGS_WINDOW = 20_000
MEMORY_LOGS = deque(maxlen=MEMORY_LOGS_WINDOW)

VIEWERS_LOCK = threading.Lock()
ACTIVE_VIEWERS = {}
VIEWER_TTL_SEC = 25

os.makedirs(LOG_DIR, exist_ok=True)

file_handler = RotatingFileHandler(
    SYSTEM_LOG_FILE, maxBytes=MAX_BYTES, backupCount=BACKUP_COUNT, encoding="utf-8"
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

COLORS = {
    "ACTION": "\033[94m", "WARN": "\033[93m", "ERROR": "\033[91m",
    "REPAIR": "\033[95m", "TELEMETRY": "\033[90m",
    "RESET": "\033[0m", "BOLD": "\033[1m"
}


def load_logs_from_disk():
    try:
        lines = []
        for suffix in ('', *(f'.{n}' for n in range(1, BACKUP_COUNT + 1))):
            remaining = MEMORY_LOGS_WINDOW - len(lines)
            if not remaining:
                break
            try:
                with open(SYSTEM_LOG_FILE + suffix, encoding="utf-8", errors="ignore") as stream:
                    lines[:0] = deque(stream, maxlen=remaining)
            except FileNotFoundError:
                continue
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
                    "time": time_only, "datetime": dt_str,
                    "cat": cat_str.strip().upper(), "obj": obj_title,
                    "msg": clean_msg, "level": level_str.strip().upper()
                })
        with LOG_LOCK:
            MEMORY_LOGS.clear()
            MEMORY_LOGS.extend(loaded_items)
    except Exception as e:
        print(f"⚠️ Ошибка подгрузки логов KKM: {e}")


def cleanup_stale_viewers():
    with VIEWERS_LOCK:
        now = time.time()
        expired = [vid for vid, ts in ACTIVE_VIEWERS.items() if now - ts > VIEWER_TTL_SEC]
        for vid in expired:
            del ACTIVE_VIEWERS[vid]
        if not ACTIVE_VIEWERS:
            with LOG_LOCK:
                MEMORY_LOGS.clear()


def register_viewer(viewer_id: str):
    if not viewer_id:
        return
    with VIEWERS_LOCK:
        was_empty = len(ACTIVE_VIEWERS) == 0
        ACTIVE_VIEWERS[viewer_id] = time.time()
        if was_empty:
            load_logs_from_disk()


def unregister_viewer(viewer_id: str):
    with VIEWERS_LOCK:
        if viewer_id in ACTIVE_VIEWERS:
            del ACTIVE_VIEWERS[viewer_id]
        if not ACTIVE_VIEWERS:
            with LOG_LOCK:
                MEMORY_LOGS.clear()


def has_active_viewers():
    cleanup_stale_viewers()
    with VIEWERS_LOCK:
        return len(ACTIVE_VIEWERS) > 0


def log_event(category: str, message: str, obj_title: str = "", level: str = "INFO"):
    now = time.strftime("%H:%M:%S")
    full_date = time.strftime("%Y-%m-%d %H:%M:%S")
    formatted_msg = f"[{obj_title}] {message}" if obj_title else message

    extra_data = {"category": category.upper()}
    if level == "WARNING" or category == "WARN":
        logger_instance.warning(formatted_msg, extra=extra_data)
    elif level == "ERROR" or category == "ERROR":
        logger_instance.error(formatted_msg, extra=extra_data)
    elif category == "TELEMETRY":
        logger_instance.debug(formatted_msg, extra=extra_data)
    else:
        logger_instance.info(formatted_msg, extra=extra_data)

    if has_active_viewers():
        log_item = {
            "id": str(time.time_ns()),
            "time": now, "datetime": full_date,
            "cat": category.upper(), "obj": obj_title,
            "msg": message, "level": level.upper()
        }
        with LOG_LOCK:
            MEMORY_LOGS.append(log_item)


def log_action(msg: str, obj: str = ""): log_event("ACTION", msg, obj, "INFO")
def log_warn(msg: str, obj: str = ""): log_event("WARN", msg, obj, "WARNING")
def log_error(msg: str, obj: str = ""): log_event("WARN", msg, obj, "ERROR")
def log_repair(msg: str, obj: str = ""): log_event("REPAIR", msg, obj, "INFO")
def log_telemetry(msg: str, obj: str = ""): log_event("TELEMETRY", msg, obj, "DEBUG")


def get_system_logs(viewer_id: str = "", categories=None, search=None, limit=100, offset=0):
    if viewer_id:
        register_viewer(viewer_id)
    elif not has_active_viewers():
        load_logs_from_disk()
    with LOG_LOCK:
        logs = list(MEMORY_LOGS)
    if categories:
        cat_set = set(c.upper() for c in categories)
        logs = [l for l in logs if l["cat"] in cat_set or (l["cat"] == "ERROR" and "WARN" in cat_set)]
    if search:
        s = search.lower()
        logs = [l for l in logs if s in l["msg"].lower() or s in l["obj"].lower()]
    logs.reverse()
    return logs[offset:offset + limit], len(logs)


def clear_system_logs():
    with LOG_LOCK:
        MEMORY_LOGS.clear()
    file_handler.acquire()
    try:
        with open(SYSTEM_LOG_FILE, "w", encoding="utf-8"):
            pass
        for n in range(1, BACKUP_COUNT + 1):
            try:
                os.remove(f"{SYSTEM_LOG_FILE}.{n}")
            except FileNotFoundError:
                pass
    finally:
        file_handler.release()
