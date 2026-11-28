#!/usr/bin/env bash
# Standalone PostgreSQL, no TCP listener, no project DB credentials or destructive fixtures.
set -eu
cd "$(dirname "$0")/.."
work=$(mktemp -d)
cleanup(){ pg_ctl -D "$work/data" -m fast -w stop >/dev/null 2>&1 || :; rm -rf -- "$work"; }
trap cleanup EXIT
initdb -D "$work/data" -U chat_test -A trust --no-locale -E UTF8 >/dev/null
pg_ctl -D "$work/data" -l "$work/log" -o "-h '' -k '$work' -p 55432" -w start >/dev/null
export CHAT_TEST_PG_SOCKET="$work"
.venv/bin/python -m pytest -q tests/test_chat.py
.venv/bin/python tests/chat_browser_smoke.py
