"""Доступность ККМ по месячным CSV программы py_kkm."""
import csv
import logging
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

from .kkm_config import LOG_DIR

UPTIME_DIR = Path(LOG_DIR) / 'uptime'
PERIODS = {
    '24h': ('24ч', 1), '7d': ('7д', 7), '14d': ('14д', 14),
    '30d': ('30д', 30), '90d': ('90д', 90), 'all': ('всё', None),
}
DEFAULT_PERIOD = '7d'
CACHE_TTL = 90
_cache = {}
_cache_lock = threading.Lock()
_write_lock = threading.Lock()
MAX_MONTHLY_BYTES = 50 * 1024 * 1024
_last_write = {}


def record_snapshot(obj, result):
    now = datetime.now()
    online = result.get('online')
    if online is None:
        return
    error = ''
    if not online:
        error = result.get('error') or next(
            (d['Error'] for d in result.get('devices', []) if d.get('Error')), 'Сервер офлайн')
    row = [
        now.isoformat(timespec='seconds'), obj['id'], f"{obj['city']} - {obj['name']}"[:512],
        'online' if online else 'offline', result.get('uptime', ''), str(error).replace('\n', ' ')[:512],
    ]
    try:
        with _write_lock:
            # Persistent history already exists; cap new writes without deleting
            # old user history. Coalesce rapid refreshes per object.
            timestamp = time.monotonic()
            key = (str(UPTIME_DIR), obj['id'])
            if timestamp - _last_write.get(key, -60) < 30:
                return
            UPTIME_DIR.mkdir(parents=True, exist_ok=True)
            path = UPTIME_DIR / f'{now:%Y-%m}.csv'
            if path.exists() and path.stat().st_size >= MAX_MONTHLY_BYTES:
                return
            with path.open('a', encoding='utf-8', newline='') as stream:
                writer = csv.writer(stream)
                if stream.tell() == 0:
                    writer.writerow(['ts', 'obj_id', 'obj_name', 'status', 'server_uptime', 'last_error'])
                writer.writerow(row)
                _last_write[key] = timestamp
                if len(_last_write) > 20000:
                    _last_write.clear()
    except OSError:
        logging.getLogger(__name__).exception('Не удалось записать доступность ККМ')


def _read_rows(days):
    now = datetime.now()
    cutoff = now - timedelta(days=days) if days else datetime.min
    for path in sorted(UPTIME_DIR.glob('????-??.csv')):
        if path.stem < cutoff.isoformat()[:7]:
            continue
        try:
            with path.open(encoding='utf-8-sig', errors='replace', newline='') as stream:
                for row in csv.reader(stream):
                    if len(row) < 6 or not row[1] or row[3] not in ('online', 'offline'):
                        continue
                    try:
                        ts = datetime.fromisoformat(row[0])
                    except ValueError:
                        continue
                    if ts.tzinfo is None and cutoff <= ts <= now:
                        yield ts, row[1], row[2], row[3], row[5]
        except (OSError, csv.Error):
            logging.getLogger(__name__).exception('Не удалось прочитать %s', path.name)


def _calculate(days):
    summary, bars, incidents = {}, {}, {}
    previous = {}
    for ts, oid, name, status, error in sorted(_read_rows(days), key=lambda r: r[0]):
        day = ts.date().isoformat()
        stamp = ts.isoformat(timespec='seconds')
        if oid not in summary:
            summary[oid] = dict(obj_id=oid, total_points=0, online_points=0, incidents=0, downtime_sec=0)
            bars[oid], incidents[oid] = [], []
        totals = summary[oid]
        if not bars[oid] or bars[oid][-1]['date'] != day:
            bars[oid].append(dict(date=day, total=0, online=0, incidents=0, downtime_sec=0))
        bar = bars[oid][-1]
        totals.update(obj_name=name, current_status=status, last_ts=stamp)
        totals['total_points'] += 1
        bar['total'] += 1
        outages = incidents[oid]
        if outages and outages[-1]['ongoing']:
            # До следующей пробы считаем состояние прежним. Пропуски в истории
            # свыше 30 минут не считаем подтверждённым временем простоя.
            elapsed = int((ts - previous[oid]).total_seconds())
            outage = outages[-1]
            if elapsed <= 1800:
                totals['downtime_sec'] += elapsed
                bar['downtime_sec'] += elapsed
                outage['duration_sec'] += elapsed
            outage.update(end=stamp, ongoing=status == 'offline')
        elif status == 'offline':
            totals['incidents'] += 1
            bar['incidents'] += 1
            outages.append(dict(start=stamp, end=stamp, duration_sec=0,
                                reason=error or 'Сервер офлайн', ongoing=True))
        if status == 'online':
            totals['online_points'] += 1
            bar['online'] += 1
        previous[oid] = ts

    for oid, totals in summary.items():
        totals['uptime_pct'] = round(100 * totals['online_points'] / totals['total_points'], 2)
        incidents[oid].reverse()
        for bar in bars[oid]:
            bar['uptime_pct'] = round(100 * bar['online'] / bar['total'], 2)
            bar['downtime_min'] = round(bar.pop('downtime_sec') / 60, 1)
    return summary, bars, incidents


def statistics(period):
    # Один проход по истории для сводки, мини-графиков и детализации всех касс.
    with _cache_lock:
        expires, data = _cache.get(period, (0, None))
        if expires <= time.monotonic():
            data = _calculate(PERIODS[period][1])
            _cache[period] = time.monotonic() + CACHE_TTL, data
        return data
