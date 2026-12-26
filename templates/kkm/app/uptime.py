"""
FEAT-03: Аналитика аптайма площадок на основе телеметрии.

Данные пишутся в logs/uptime/YYYY-MM.csv (append-only, ротация по месяцам,
старые файлы НЕ удаляются).

Строка CSV:
    ts,obj_id,obj_name,status,server_uptime,last_error

status: online | offline
Гранулярность: 1 запись на объект за такт опроса (сейчас ~10 мин).
"""

import os
import csv
import glob
import time
import datetime
import threading

UPTIME_DIR = os.path.join("logs", "uptime")
WRITE_LOCK = threading.Lock()

# --- ИН-МЕМОРИ КЕШ АГРЕГАТОВ ---
# Данные обновляются раз в ~10 мин (такт опроса), поэтому TTL 90 сек безопасен:
# агрегаты считаются из CSV один раз и отдаются всем пользователям из памяти.
CACHE_TTL_SEC = 90
_CACHE = {}          # key -> (expires_ts, value)
_CACHE_LOCK = threading.Lock()


def _cache_get(key):
    with _CACHE_LOCK:
        item = _CACHE.get(key)
        if item and item[0] > time.time():
            return item[1]
        if item:
            _CACHE.pop(key, None)
    return None


def _cache_set(key, value, ttl=CACHE_TTL_SEC):
    with _CACHE_LOCK:
        _CACHE[key] = (time.time() + ttl, value)
    return value


def invalidate_cache():
    """Сбросить кеш (например, после бэкфилла или ручного опроса)."""
    with _CACHE_LOCK:
        _CACHE.clear()

# Допустимые периоды: (код, человекочитаемое, длительность в секундах или None=всё)
PERIODS = [
    ("24h", "24ч", 24 * 3600),
    ("7d", "7д", 7 * 24 * 3600),
    ("30d", "30д", 30 * 24 * 3600),
    ("90d", "90д", 90 * 24 * 3600),
    ("all", "всё", None),
]
PERIOD_MAP = {code: (label, dur) for code, label, dur in PERIODS}
# Служебный период для мини-баров в таблице (в переключателе не показываем)
PERIOD_MAP["14d"] = ("14д", 14 * 24 * 3600)
DEFAULT_PERIOD = "7d"


def ensure_uptime_dir():
    if not os.path.exists(UPTIME_DIR):
        os.makedirs(UPTIME_DIR, exist_ok=True)


def _month_path(ts=None):
    """Путь к месячному CSV по дате (по умолчанию — текущий месяц)."""
    ensure_uptime_dir()
    if ts is None:
        ts = datetime.datetime.now()
    return os.path.join(UPTIME_DIR, ts.strftime("%Y-%m") + ".csv")


def _all_month_files():
    """Все месячные CSV, отсортированные по имени (== по времени)."""
    ensure_uptime_dir()
    return sorted(glob.glob(os.path.join(UPTIME_DIR, "*.csv")))


# ----------------------------------------------------------------------------
# ЗАПИСЬ
# ----------------------------------------------------------------------------
def record_snapshot(obj, result):
    """
    Пишет одну строку аптайма за текущий такт опроса.
    Вызывается в конце check_single_object_sync().

    obj    — объект из objects.json (нужны id, city, name)
    result — результат check_single_object_sync (online, uptime, error, devices)
    """
    try:
        now = datetime.datetime.now()
        status = "online" if result.get("online") else "offline"

        # Причина простоя: первая ошибка устройства либо общая ошибка опроса
        last_error = ""
        if status == "offline":
            err = result.get("error")
            if err:
                last_error = str(err)
            else:
                for d in result.get("devices", []) or []:
                    if d.get("Error"):
                        last_error = str(d.get("Error"))
                        break
            if not last_error:
                last_error = "Сервер офлайн"

        obj_name = f"{obj.get('city', '')} - {obj.get('name', '')}".strip(" -")
        server_uptime = result.get("uptime", "") or ""

        row = [
            now.strftime("%Y-%m-%dT%H:%M:%S"),
            obj.get("id", ""),
            obj_name,
            status,
            server_uptime,
            last_error.replace("\n", " ").replace(",", ";"),
        ]

        path = _month_path(now)
        new_file = not os.path.exists(path)

        with WRITE_LOCK:
            with open(path, "a", encoding="utf-8", newline="") as f:
                w = csv.writer(f)
                if new_file:
                    w.writerow(["ts", "obj_id", "obj_name", "status", "server_uptime", "last_error"])
                w.writerow(row)
    except Exception:
        # Никогда не роняем основной цикл опроса из-за аналитики
        pass


# ----------------------------------------------------------------------------
# ЧТЕНИЕ / АНАЛИТИКА
# ----------------------------------------------------------------------------
def _parse_ts(s):
    """Быстрый парсер фиксированного формата 'YYYY-MM-DDTHH:MM:SS' (без strptime)."""
    try:
        # "2026-11-21T02:02:25" -> год, месяц, день, час, мин, сек
        return datetime.datetime(
            int(s[0:4]), int(s[5:7]), int(s[8:10]),
            int(s[11:13]), int(s[14:16]), int(s[17:19]),
        )
    except Exception:
        return None


def _read_rows(period_code):
    """
    Читает строки за период (по всем месячным файлам).
    Кешируется по периоду: summary/bars/incidents/all_bars одного периода
    читают CSV ОДИН раз (а не заново на каждый вызов).
    Возвращает список кортежей (ts_dt, obj_id, obj_name, status, last_error).
    """
    cache_key = f"rows:{period_code}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    return _cache_set(cache_key, _read_rows_uncached(period_code))


def _read_rows_uncached(period_code):
    label, dur = PERIOD_MAP.get(period_code, PERIOD_MAP[DEFAULT_PERIOD])
    now = datetime.datetime.now()
    cutoff = (now - datetime.timedelta(seconds=dur)) if dur else None
    cutoff_str = cutoff.strftime("%Y-%m-%dT%H:%M:%S") if cutoff else None

    rows = []
    for path in _all_month_files():
        try:
            with open(path, "r", encoding="utf-8", errors="ignore", newline="") as f:
                reader = csv.reader(f)
                try:
                    next(reader)  # пропускаем заголовок
                except StopIteration:
                    continue
                for row in reader:
                    if len(row) < 6:
                        continue
                    ts_s = row[0]
                    # Быстрый отсев по строке ДО парсинга даты (формат ISO сортируется лексикографически)
                    if cutoff_str and ts_s < cutoff_str:
                        continue
                    ts_dt = _parse_ts(ts_s)
                    if ts_dt is None:
                        continue
                    rows.append((ts_dt, row[1], row[2], row[3], row[5]))
        except Exception:
            continue

    rows.sort(key=lambda x: x[0])
    return rows


def available_periods():
    """Какие периоды реально имеют данные."""
    rows_present = bool(_all_month_files())
    return [
        {"code": code, "label": label}
        for code, label, _ in PERIODS
        if rows_present
    ]


def summary(period_code=DEFAULT_PERIOD):
    """
    Сводка по каждой площадке за период (кешируется).
    Возвращает dict: {obj_id: {obj_id, obj_name, uptime_pct, incidents,
                                downtime_sec, total_points, online_points,
                                current_status, last_ts}}
    """
    cache_key = f"summary:{period_code}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    return _cache_set(cache_key, _compute_summary(period_code))


def _compute_summary(period_code):
    rows = _read_rows(period_code)

    per_obj = {}
    for ts_dt, obj_id, obj_name, status, last_error in rows:
        if not obj_id:
            continue
        agg = per_obj.get(obj_id)
        if agg is None:
            agg = {
                "obj_id": obj_id,
                "obj_name": obj_name,
                "total_points": 0,
                "online_points": 0,
                "downtime_sec": 0,
                "incidents": 0,
                "current_status": status,
                "last_ts": ts_dt,
                "_prev_status": None,
                "_prev_ts": None,
            }
            per_obj[obj_id] = agg

        agg["obj_name"] = obj_name or agg["obj_name"]
        agg["total_points"] += 1
        if status == "online":
            agg["online_points"] += 1

        # Инцидент = переход online -> offline (или первый offline после старта периода)
        prev = agg["_prev_status"]
        if status == "offline" and prev != "offline":
            agg["incidents"] += 1

        # Накопление простоя: если текущая точка offline — добавляем дельту до неё
        if status == "offline" and agg["_prev_ts"] is not None:
            delta = (ts_dt - agg["_prev_ts"]).total_seconds()
            # ограничиваем разумным шагом (не более 30 мин на одну точку)
            if 0 < delta <= 1800:
                agg["downtime_sec"] += delta

        agg["_prev_status"] = status
        agg["_prev_ts"] = ts_dt
        agg["current_status"] = status
        agg["last_ts"] = ts_dt

    result = {}
    for obj_id, agg in per_obj.items():
        total = agg["total_points"]
        online = agg["online_points"]
        agg["uptime_pct"] = round(online * 100.0 / total, 2) if total else None
        agg.pop("_prev_status", None)
        agg.pop("_prev_ts", None)
        agg["last_ts"] = agg["last_ts"].strftime("%Y-%m-%dT%H:%M:%S")
        result[obj_id] = agg

    return result


def bars(obj_id, period_code=DEFAULT_PERIOD):
    """
    Полоса доступности по дням для одной площадки (кешируется).
    Возвращает список: [{date, uptime_pct, total, online, incidents, downtime_min}]
    """
    cache_key = f"bars:{obj_id}:{period_code}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    return _cache_set(cache_key, _compute_bars(obj_id, period_code))


def _compute_bars(obj_id, period_code):
    rows = [r for r in _read_rows(period_code) if r[1] == obj_id]

    days = {}
    prev_day = None
    for ts_dt, _oid, _name, status, _err in rows:
        day = ts_dt.strftime("%Y-%m-%d")
        b = days.get(day)
        if b is None:
            b = {"date": day, "total": 0, "online": 0, "downtime_sec": 0,
                 "incidents": 0, "_prev_status": None, "_prev_ts": None}
            days[day] = b

        b["total"] += 1
        if status == "online":
            b["online"] += 1
        if status == "offline" and b["_prev_status"] != "offline":
            b["incidents"] += 1
        if status == "offline" and b["_prev_ts"] is not None:
            delta = (ts_dt - b["_prev_ts"]).total_seconds()
            if 0 < delta <= 1800:
                b["downtime_sec"] += delta
        b["_prev_status"] = status
        b["_prev_ts"] = ts_dt

    out = []
    for day in sorted(days.keys()):
        b = days[day]
        total = b["total"]
        out.append({
            "date": day,
            "total": total,
            "online": b["online"],
            "uptime_pct": round(b["online"] * 100.0 / total, 2) if total else None,
            "incidents": b["incidents"],
            "downtime_min": round(b["downtime_sec"] / 60.0, 1),
        })
    return out


def incidents(obj_id, period_code=DEFAULT_PERIOD):
    """
    Список интервалов простоя для площадки (кешируется).
    Возвращает: [{start, end, duration_sec, reason, ongoing}]
    """
    cache_key = f"incidents:{obj_id}:{period_code}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    return _cache_set(cache_key, _compute_incidents(obj_id, period_code))


def _compute_incidents(obj_id, period_code):
    rows = [r for r in _read_rows(period_code) if r[1] == obj_id]

    result = []
    cur = None  # текущий инцидент
    prev_ts = None

    for ts_dt, _oid, _name, status, last_error in rows:
        if status == "offline":
            if cur is None:
                cur = {"start": ts_dt, "end": ts_dt, "reason": last_error or "Сервер офлайн"}
            else:
                cur["end"] = ts_dt
                if last_error:
                    cur["reason"] = last_error
        else:  # online
            if cur is not None:
                dur = (cur["end"] - cur["start"]).total_seconds()
                result.append({
                    "start": cur["start"].strftime("%Y-%m-%dT%H:%M:%S"),
                    "end": cur["end"].strftime("%Y-%m-%dT%H:%M:%S"),
                    "duration_sec": int(dur),
                    "reason": cur["reason"],
                    "ongoing": False,
                })
                cur = None
        prev_ts = ts_dt

    # Незакрытый инцидент в конце периода (площадка всё ещё офлайн)
    if cur is not None:
        dur = (cur["end"] - cur["start"]).total_seconds()
        result.append({
            "start": cur["start"].strftime("%Y-%m-%dT%H:%M:%S"),
            "end": cur["end"].strftime("%Y-%m-%dT%H:%M:%S"),
            "duration_sec": int(dur),
            "reason": cur["reason"],
            "ongoing": True,
        })

    # Свежие инциденты сверху
    result.sort(key=lambda x: x["start"], reverse=True)
    return result


def all_bars(period_code="14d"):
    """
    Мини-бары по дням для ВСЕХ площадок за один проход по CSV (кешируется).
    Возвращает dict: {obj_id: [ {date, uptime_pct, incidents, downtime_min}, ... ]}

    Это заменяет N отдельных запросов /detail со стороны фронта
    (устраняет «зависание» при Ctrl+F5 из-за 44 параллельных парсингов CSV).
    """
    cache_key = f"all_bars:{period_code}"
    cached = _cache_get(cache_key)
    if cached is not None:
        return cached
    return _cache_set(cache_key, _compute_all_bars(period_code))


def _compute_all_bars(period_code):
    rows = _read_rows(period_code)

    # per_obj[obj_id][day] = аккумулятор дня
    per_obj = {}
    for ts_dt, obj_id, _name, status, _err in rows:
        if not obj_id:
            continue
        day = ts_dt.strftime("%Y-%m-%d")
        obj_days = per_obj.get(obj_id)
        if obj_days is None:
            obj_days = {}
            per_obj[obj_id] = obj_days
        b = obj_days.get(day)
        if b is None:
            b = {"date": day, "total": 0, "online": 0, "downtime_sec": 0,
                 "incidents": 0, "_prev_status": None, "_prev_ts": None}
            obj_days[day] = b

        b["total"] += 1
        if status == "online":
            b["online"] += 1
        if status == "offline" and b["_prev_status"] != "offline":
            b["incidents"] += 1
        if status == "offline" and b["_prev_ts"] is not None:
            delta = (ts_dt - b["_prev_ts"]).total_seconds()
            if 0 < delta <= 1800:
                b["downtime_sec"] += delta
        b["_prev_status"] = status
        b["_prev_ts"] = ts_dt

    out = {}
    for obj_id, obj_days in per_obj.items():
        days = []
        for day in sorted(obj_days.keys()):
            b = obj_days[day]
            total = b["total"]
            days.append({
                "date": day,
                "total": total,
                "online": b["online"],
                "uptime_pct": round(b["online"] * 100.0 / total, 2) if total else None,
                "incidents": b["incidents"],
                "downtime_min": round(b["downtime_sec"] / 60.0, 1),
            })
        out[obj_id] = days
    return out
