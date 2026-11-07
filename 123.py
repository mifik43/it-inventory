"""
Применяет ALTER TABLE в ту БД, к которой реально подключается Flask.
Запуск:  .venv/bin/python fix_columns.py
"""
import os
import sys

# --- Импортируем приложение. Подставьте свой модуль, если имя другое ---
APP_CANDIDATES = [
    "app:app",
    "main:app",
    "run:app",
    "wsgi:app",
    "server:app",
]

app = None
for cand in APP_CANDIDATES:
    mod, _, attr = cand.partition(":")
    if not attr:
        attr = "app"
    try:
        module = __import__(mod, fromlist=[attr])
        app = getattr(module, attr, None)
        if app is not None:
            print(f"[ok] Загружено приложение: {cand}")
            break
    except (ImportError, AttributeError):
        continue

if app is None:
    print("[!] Не удалось найти Flask-приложение.")
    print("    Откройте fix_columns.py и укажите правильный модуль в APP_CANDIDATES")
    print("    Например: 'app:create_app' если у вас фабрика")
    sys.exit(1)

from sqlalchemy import text
from templates.base.database_helper import db

with app.app_context():
    # ---- 1. Куда реально подключено приложение ----
    url = db.engine.url
    safe = url.render_as_string(hide_password=True)
    print("\n=== База данных, которую использует приложение ===")
    print(f"  host: {url.host}")
    print(f"  port: {url.port}")
    print(f"  db:   {url.database}")
    print(f"  user: {url.username}")
    print(f"  uri:  {safe}\n")

    # ---- 2. Какие колонки есть сейчас ----
    with db.engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT table_schema, column_name, data_type
            FROM information_schema.columns
            WHERE table_name = 'network_graph_devices'
            ORDER BY table_schema, ordinal_position
        """)).all()

    if not rows:
        print("[!] Таблица network_graph_devices не найдена ни в одной схеме.")
        sys.exit(1)

    schemas = {}
    for schema, col, dtype in rows:
        schemas.setdefault(schema, []).append(col)

    print("=== Схемы и колонки ДО миграции ===")
    for schema, cols in schemas.items():
        print(f"  [{schema}] {cols}")
        missing = [c for c in ("login", "password_entry_id", "password_encrypted")
                   if c not in cols]
        if missing:
            print(f"      отсутствуют: {missing}")

    # ---- 3. Применяем ALTER во всех схемах, где есть таблица ----
    print("\n=== Применяю ALTER ===")
    with db.engine.begin() as conn:      # begin() = автокоммит
        for schema in schemas:
            fqtn = f'"{schema}".network_graph_devices'
            for col, typ in [
                ("login",            "VARCHAR(200) DEFAULT ''"),
                ("password_entry_id", "INTEGER"),
                ("password_encrypted", "TEXT"),
            ]:
                if col not in schemas[schema]:
                    conn.execute(text(
                        f"ALTER TABLE {fqtn} ADD COLUMN IF NOT EXISTS {col} {typ}"
                    ))
                    print(f"  + {schema}.network_graph_devices.{col}")
                else:
                    print(f"  = {schema}.network_graph_devices.{col} (уже есть)")

    # ---- 4. Проверка ----
    print("\n=== Проверка ПОСЛЕ миграции ===")
    with db.engine.connect() as conn:
        rows = conn.execute(text("""
            SELECT table_schema, column_name
            FROM information_schema.columns
            WHERE table_name = 'network_graph_devices'
            ORDER BY table_schema, ordinal_position
        """)).all()

    after = {}
    for schema, col in rows:
        after.setdefault(schema, []).append(col)

    ok = True
    for schema, cols in after.items():
        print(f"  [{schema}] {cols}")
        for required in ("login", "password_entry_id", "password_encrypted"):
            if required not in cols:
                print(f"      ✗ всё ещё отсутствует: {required}")
                ok = False

    if ok:
        print("\n[✓] Готово. Перезапустите Flask-приложение.")
    else:
        print("\n[!] Не все колонки появились. Проверьте права пользователя БД.")
        sys.exit(2)