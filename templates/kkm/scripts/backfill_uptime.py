"""
FEAT-03: Разовый бэкфилл аптайма из логов телеметрии.

Читает system.log + .1 + .2 (в хронологическом порядке: старые первыми),
восстанавливает онлайн/офлайн по площадкам и пишет месячные CSV в logs/uptime/.

Запуск (из корня проекта ~/py_kkm):
    .venv/bin/python -m scripts.backfill_uptime

Сигнатуры в логе:
  ONLINE : [DEBUG  ] [TELEMETRY] [Город - Площадка] POST GetDataKKT #N [200, ...ms]
           [DEBUG  ] [TELEMETRY] [Город - Площадка] GET /UnitSettings/N [200, ...ms]
  OFFLINE: [WARNING] [WARN     ] [Город - Площадка] Сервер офлайн (host:port)

Бакетинг: 10 минут на объект (берём последний статус в окне).
"""

import os
import re
import sys
import csv
import glob
import datetime
from collections import defaultdict

LOG_DIR = "logs"
UPTIME_DIR = os.path.join(LOG_DIR, "uptime")
BUCKET_SEC = 600  # 10 минут

# [2026-11-21 02:02:25] [DEBUG  ] [TELEMETRY] [Ижевск - Талисман РЦ] POST GetDataKKT #1 [200, 1198ms]
RE_LINE = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\]\s+\[[^\]]*\]\s+\[(\w+)\s*\]\s+\[([^\]]+)\]\s+(.*)$")
RE_HTTP_OK = re.compile(r"\[200[,]")
RE_OFFLINE = re.compile(r"Сервер офлайн")


def _rotation_files_oldest_first():
    """system.log.2 -> system.log.1 -> system.log (старые первыми)."""
    files = []
    for i in range(2, 0, -1):
        p = os.path.join(LOG_DIR, f"system.log.{i}")
        if os.path.exists(p):
            files.append(p)
    p = os.path.join(LOG_DIR, "system.log")
    if os.path.exists(p):
        files.append(p)
    return files


def _load_name_to_obj():
    """Строим карту 'Город - Площадка' -> obj_id из objects.json."""
    import json
    mapping = {}
    try:
        with open("objects.json", "r", encoding="utf-8") as f:
            objects = json.load(f)
        for o in objects:
            key = f"{o.get('city', '')} - {o.get('name', '')}".strip(" -")
            mapping[key] = o.get("id", "")
    except Exception as e:
        print(f"[!] Не удалось прочитать objects.json: {e}")
    return mapping


def main():
    name_to_obj = _load_name_to_obj()
    print(f"[i] Объектов в маппинге: {len(name_to_obj)}")

    files = _rotation_files_oldest_first()
    print(f"[i] Файлы логов (старые первыми): {files}")

    # buckets[obj_id][bucket_ts] = (status, name, last_error)
    buckets = defaultdict(dict)
    unmatched = set()

    total_lines = 0
    for path in files:
        print(f"[i] Читаю {path} ...")
        with open(path, "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                total_lines += 1
                if "TELEMETRY" not in line and "Сервер офлайн" not in line:
                    continue
                m = RE_LINE.match(line.rstrip("\n"))
                if not m:
                    continue
                ts_str, category, obj_name, msg = m.groups()
                obj_id = name_to_obj.get(obj_name)
                if not obj_id:
                    unmatched.add(obj_name)
                    continue
                try:
                    ts = datetime.datetime.strptime(ts_str, "%Y-%m-%d %H:%M:%S")
                except Exception:
                    continue
                bucket_ts = ts.replace(second=0, microsecond=0)
                bucket_ts = bucket_ts - datetime.timedelta(minutes=bucket_ts.minute % (BUCKET_SEC // 60))

                if "Сервер офлайн" in msg:
                    status = "offline"
                    err = "Сервер офлайн"
                elif category.strip() == "TELEMETRY" and RE_HTTP_OK.search(msg):
                    status = "online"
                    err = ""
                else:
                    continue

                # последний статус в бакете побеждает
                buckets[obj_id][bucket_ts] = (status, obj_name, err)

    print(f"[i] Прочитано строк: {total_lines}")
    if unmatched:
        print(f"[!] Площадок без obj_id (пропущены): {len(unmatched)}")
        for n in sorted(unmatched)[:10]:
            print(f"      - {n}")

    # Пишем месячные CSV
    os.makedirs(UPTIME_DIR, exist_ok=True)
    # очищаем старые результаты бэкфилла, чтобы не дублировать при повторном запуске
    for old in glob.glob(os.path.join(UPTIME_DIR, "*.csv")):
        os.remove(old)

    # Группируем по месяцам
    by_month = defaultdict(list)
    for obj_id, bmap in buckets.items():
        for bts, (status, obj_name, err) in bmap.items():
            by_month[bts.strftime("%Y-%m")].append((bts, obj_id, obj_name, status, err))

    total_rows = 0
    for month, rows in sorted(by_month.items()):
        rows.sort(key=lambda x: x[0])
        path = os.path.join(UPTIME_DIR, month + ".csv")
        with open(path, "w", encoding="utf-8", newline="") as f:
            w = csv.writer(f)
            w.writerow(["ts", "obj_id", "obj_name", "status", "server_uptime", "last_error"])
            for bts, obj_id, obj_name, status, err in rows:
                w.writerow([
                    bts.strftime("%Y-%m-%dT%H:%M:%S"),
                    obj_id,
                    obj_name,
                    status,
                    "",  # server_uptime в старых логах не пишется
                    err.replace("\n", " ").replace(",", ";"),
                ])
                total_rows += 1
        print(f"[+] {path}: {len(rows)} строк")

    print(f"[✓] Готово. Всего строк: {total_rows} по {len(by_month)} месяцам.")


if __name__ == "__main__":
    main()
