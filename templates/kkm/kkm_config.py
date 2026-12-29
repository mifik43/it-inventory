import json
import os
import tempfile
import re
from contextlib import contextmanager
from copy import deepcopy

from sqlalchemy import select, update, delete, func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert

from models import KKMRegistryState, KKMRegistryObject, db
from templates.password_manager.crypto import encrypt_password, decrypt_password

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


class RegistryConflict(RuntimeError):
    """Registry mutation would remove a CMDB-linked object."""


class RegistryError(RuntimeError):
    """Sanitized failure: never include file contents, credentials or encryption key."""


def _validate_objects(objects):
    if not isinstance(objects, list) or len(objects) > 10000:
        raise RegistryError('Некорректный формат реестра ККМ.')
    seen = set()
    for obj in objects:
        if not isinstance(obj, dict):
            raise RegistryError('Некорректная запись реестра ККМ.')
        oid = obj.get('id')
        if not isinstance(oid, str) or not re.fullmatch(r'[\w.-]{1,128}', oid) or oid in seen:
            raise RegistryError('Некорректный или повторяющийся ID в реестре ККМ.')
        seen.add(oid)
        for key in ('city', 'name', 'host'):
            if not isinstance(obj.get(key), str) or not obj[key].strip():
                raise RegistryError('Некорректная запись реестра ККМ.')
        # Legacy imports may contain a numeric string for the port.
        if not re.fullmatch(r'[\w.-]+', obj['host']):
            raise RegistryError('Некорректный адрес в реестре ККМ.')
        port = obj.get('port', 50578)
        if not isinstance(port, (int, str)) or isinstance(port, bool):
            raise RegistryError('Некорректный порт в реестре ККМ.')
        try:
            port = int(port)
        except (ValueError, TypeError):
            raise RegistryError('Некорректный порт в реестре ККМ.') from None
        if not 1 <= port <= 65535:
            raise RegistryError('Некорректный порт в реестре ККМ.')
        obj['port'] = port
        if obj.get('scheme', 'http') not in ('http', 'https'):
            raise RegistryError('Некорректный транспорт в реестре ККМ.')
        for key in ('user', 'password'):
            if key in obj and not isinstance(obj[key], str):
                raise RegistryError('Некорректные учетные данные в реестре ККМ.')
    return objects


def _legacy_objects():
    try:
        # Never log or expose the source: legacy files contain plaintext secrets.
        with open(OBJECTS_FILE, encoding='utf-8') as f:
            raw = f.read(64 * 1024 * 1024 + 1)
            if len(raw) > 64 * 1024 * 1024:
                raise RegistryError('Слишком большой файл реестра ККМ.')
            return _validate_objects(json.loads(raw))
    except FileNotFoundError:
        return None
    except (OSError, UnicodeError, ValueError):
        raise RegistryError('Не удалось прочитать старый реестр ККМ.') from None


def _encrypted(obj):
    try:
        return encrypt_password(json.dumps(obj, ensure_ascii=False, allow_nan=False))
    except (ValueError, TypeError):
        raise RegistryError('Не удалось зашифровать реестр ККМ. Проверьте ключ хранилища.') from None


def _decrypted(row):
    try:
        obj = json.loads(decrypt_password(row.encrypted_data))
    except (ValueError, TypeError):
        raise RegistryError('Не удалось расшифровать реестр ККМ. Проверьте ключ хранилища.') from None
    if not isinstance(obj, dict) or obj.get('id') != row.object_id:
        raise RegistryError('Нарушена целостность реестра ККМ.')
    return obj


def _write_objects(conn, objects, old=None):
    objects = _validate_objects(objects)
    table = KKMRegistryObject.__table__
    previous = {obj['id']: (i, obj) for i, obj in enumerate(old or [])}
    ids = {obj['id'] for obj in objects}
    removed = set(previous) - ids
    if removed:
        from templates.cmdb.protection import source_in_use
        if source_in_use('kkm', removed, connection=conn):
            raise RegistryConflict('Объект ККМ связан с CMDB. Сначала удалите связи и элемент карты.')
        conn.execute(delete(table).where(table.c.object_id.in_(removed)))
    for i, obj in enumerate(objects):
        oid = obj['id']
        if oid not in previous:
            conn.execute(table.insert().values(object_id=oid, position=i, encrypted_data=_encrypted(obj)))
        else:
            old_pos, old_obj = previous[oid]
            values = {}
            if old_pos != i:
                values['position'] = i
            if old_obj != obj:
                values['encrypted_data'] = _encrypted(obj)
            if values:
                conn.execute(update(table).where(table.c.object_id == oid).values(**values))
    conn.execute(update(KKMRegistryState.__table__).where(KKMRegistryState.id == 1).values(initialized=True))


@contextmanager
def _locked_registry():
    # A separate, short transaction protects the full read/modify/write sequence
    # across workers; it cannot commit unrelated ORM writes.
    state = KKMRegistryState.__table__
    try:
        with db.engine.begin() as conn:
            insert = pg_insert if conn.dialect.name == 'postgresql' else sqlite_insert
            conn.execute(insert(state).values(id=1, initialized=False).on_conflict_do_nothing(index_elements=['id']))
            initialized = conn.execute(select(state.c.initialized).where(state.c.id == 1).with_for_update()).scalar_one()
            if not initialized:
                # Missing or empty legacy source must not seal an empty registry.
                # A restored nonempty file can be imported on the next access.
                legacy = _legacy_objects()
                if legacy:
                    _write_objects(conn, legacy)
                    initialized = True
            yield conn, initialized
    except SQLAlchemyError:
        raise RegistryError('Не удалось открыть реестр ККМ в базе данных.') from None


def migrate_legacy_objects():
    """Import legacy JSON once; existing DB rows are never read/decrypted on startup."""
    with _locked_registry() as (_, initialized):
        return initialized


def registry_status():
    """Read-only summary for health reporting, without opening credentials."""
    with db.engine.connect() as conn:
        state = select(KKMRegistryState.initialized).where(KKMRegistryState.id == 1).scalar_subquery()
        count_query = select(func.count()).select_from(KKMRegistryObject.__table__).scalar_subquery()
        initialized, count = conn.execute(select(state, count_query)).one()
    return {'state': 'ready' if initialized else 'uninitialized', 'count': count}


def _read_objects(conn):
    rows = conn.execute(select(KKMRegistryObject.__table__).order_by(
        KKMRegistryObject.position, KKMRegistryObject.object_id))
    return _validate_objects([_decrypted(row) for row in rows])



def registry_location_metadata(session, *, lock=False):
    """Return only location matching fields; never trigger a poll or legacy import.

    Call with lock=True inside the caller's write transaction to serialize with
    KKM registry edits before applying an organization reconciliation.
    """
    state = select(KKMRegistryState.initialized).where(KKMRegistryState.id == 1)
    if lock:
        state = state.with_for_update()
    try:
        if not session.execute(state).scalar_one_or_none():
            return None
        return [{key: value for key, value in obj.items()
                 if key in ('id', 'city', 'name', 'address', 'legal_entity')}
                for obj in _read_objects(session)]
    except SQLAlchemyError:
        raise RegistryError('Не удалось открыть реестр ККМ в базе данных.') from None


def _read_selected(conn, ids):
    statement = select(KKMRegistryObject.__table__)
    if ids is not None:
        statement = statement.where(KKMRegistryObject.object_id.in_(ids))
    rows = conn.execute(statement.order_by(KKMRegistryObject.position, KKMRegistryObject.object_id))
    return _validate_objects([_decrypted(row) for row in rows])


def load_objects(ids=None):
    """Ready registry reads are ordinary SELECTs, not serialized writers."""
    if ids is not None and not ids:
        return []
    try:
        with db.engine.connect() as conn:
            ready = conn.execute(select(KKMRegistryState.initialized).where(KKMRegistryState.id == 1)).scalar()
            if ready:
                return _read_selected(conn, ids)
    except SQLAlchemyError:
        raise RegistryError('Не удалось открыть реестр ККМ в базе данных.') from None
    # Only a missing/uninitialized registry needs the migration transaction.
    with _locked_registry() as (conn, initialized):
        return _read_selected(conn, ids) if initialized else []


@contextmanager
def edit_objects():
    """Serialize registry mutations across processes without lost updates."""
    with _locked_registry() as (conn, initialized):
        old = _read_objects(conn) if initialized else []
        objects = deepcopy(old)
        yield objects
        if objects != old:
            _write_objects(conn, objects, old)


def get_object_by_id(obj_id: str):
    objects = load_objects([obj_id])
    return objects[0] if objects else None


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
            if default_settings.get('repair_method') != 'reboot_server':
                default_settings['repair_method'] = 'reboot_server'
                default_settings['auto_repair'] = False
                default_settings.pop('auto_repair_actor_id', None)
            # Old deployments may have auto_repair=true without explicit authorization.
            if not isinstance(default_settings.get("auto_repair_actor_id"), int) or isinstance(default_settings.get("auto_repair_actor_id"), bool):
                default_settings["auto_repair"] = False
                default_settings.pop("auto_repair_actor_id", None)
            return default_settings
    except Exception:
        return default_settings


def save_server_settings(settings_data):
    atomic_save_json(SETTINGS_FILE, settings_data)