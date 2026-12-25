import json
import os
import tempfile

# Все данные ККМ хранятся в отдельной папке
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("KKM_DATA_DIR") or os.path.join(BASE_DIR, "kkm_data")
LOG_DIR = os.environ.get("KKM_LOG_DIR") or os.path.join(BASE_DIR, "logs")

os.makedirs(DATA_DIR, exist_ok=True)
os.makedirs(LOG_DIR, exist_ok=True)

OBJECTS_FILE = os.path.join(DATA_DIR, "objects.json")
SETTINGS_FILE = os.path.join(DATA_DIR, "settings.json")
DEVICES_CACHE_FILE = os.path.join(DATA_DIR, "devices_cache.json")


def atomic_save_json(filepath, data):
    directory = os.path.dirname(filepath)
    os.makedirs(directory, exist_ok=True)
    with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', dir=directory, delete=False) as tmp:
        try:
            json.dump(data, tmp, ensure_ascii=False, indent=2)
            tmp.close()
            os.replace(tmp.name, filepath)
        finally:
            if os.path.exists(tmp.name):
                os.unlink(tmp.name)


def load_objects():
    try:
        with open(OBJECTS_FILE, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def save_objects(objects_data):
    atomic_save_json(OBJECTS_FILE, objects_data)


def get_object_by_id(obj_id: str):
    for obj in load_objects():
        if obj["id"] == obj_id:
            return obj
    return None


def load_server_settings():
    default_settings = {
        "poll_interval": 300,
        "auto_repair": False,
        "repair_max_attempts": 2,
        "repair_retry_interval_min": 5,
        "repair_cooldown_hours": 4,
        "repair_target_sber": True,
        "repair_target_atol": False,
        "repair_target_printer": False,
        "repair_method": "reboot_server"
    }
    if not os.path.exists(SETTINGS_FILE):
        save_server_settings(default_settings)
        return default_settings
    try:
        with open(SETTINGS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
            default_settings.update(data)
            return default_settings
    except Exception:
        return default_settings


def save_server_settings(settings_data):
    atomic_save_json(SETTINGS_FILE, settings_data)