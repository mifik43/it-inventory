import json
import os

OBJECTS_FILE = "objects.json"
SETTINGS_FILE = "settings.json"

# Безопасная (атомарная) запись JSON-файлов для защиты от повреждения при сбоях
def atomic_save_json(filepath, data):
    try:
        dirname = os.path.dirname(filepath)
        if dirname:
            os.makedirs(dirname, exist_ok=True)
        
        temp_file = f"{filepath}.tmp"
        with open(temp_file, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            
        os.replace(temp_file, filepath)
    except Exception as e:
        try:
            with open(filepath, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
        except Exception as ex:
            print(f"Ошибка сохранения файла {filepath}: {ex}")

def load_objects():
    if not os.path.exists(OBJECTS_FILE):
        return []
    try:
        with open(OBJECTS_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        print(f"Ошибка чтения {OBJECTS_FILE}: {e}")
        return []

def save_objects(objects_data):
    atomic_save_json(OBJECTS_FILE, objects_data)

def get_object_by_id(obj_id: str):
    objects = load_objects()
    for obj in objects:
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