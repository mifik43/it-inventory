#!/usr/bin/env bash
# Disposable PostgreSQL cluster and disposable DB named test_db for migration tests.
set -Eeuo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
WORK="$(mktemp -d)"
cleanup() {
    if [[ -f "$WORK/data/PG_VERSION" ]]; then
        pg_ctl -D "$WORK/data" -m fast -w stop >/dev/null 2>&1 || true
    fi
    rm -rf -- "$WORK"
}
trap cleanup EXIT

mkdir -m 700 "$WORK/socket"
initdb -D "$WORK/data" -U migration_test -A trust --no-locale -E UTF8 >/dev/null
pg_ctl -D "$WORK/data" -l "$WORK/postgres.log" \
    -o "-h '' -k '$WORK/socket' -p 55433" -w start >/dev/null
createdb -h "$WORK/socket" -p 55433 -U migration_test test_db
export MIGRATION_TEST_DATABASE_URI="postgresql+psycopg2://migration_test@/test_db?host=$WORK/socket&port=55433"
.venv/bin/python -m pytest -q tests/test_migrations.py