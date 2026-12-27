#!/usr/bin/env bash
# Create and verify a compressed PostgreSQL custom-format backup from Compose.
set -Eeuo pipefail
umask 077

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

BACKUP_DIR="${BACKUP_DIR:-$ROOT/backups}"
STATUS_DIR="${BACKUP_STATUS_DIR:-$ROOT/backup-status}"
STAGE=config
SIZE=0

# Expose only timestamps, size and fixed stage names to the web application.
write_status() {
    local file="$1" tmp
    # Metadata only (no credentials or DB bytes); the non-root app reads it.
    if [[ ! -d "$STATUS_DIR" ]]; then
        mkdir -p -m 755 "$STATUS_DIR" || return 1
    fi
    tmp="$(mktemp "$STATUS_DIR/.status.XXXXXXXX")" || return 1
    printf '{"time":%s,"stage":"%s","bytes":%s}\n' "$(date -u +%s)" "$STAGE" "$SIZE" > "$tmp" &&
        chmod 644 "$tmp" && mv -- "$tmp" "$STATUS_DIR/$file.json"
}

finish_backup() {
    local status=$?
    if [[ -n "${TEMP:-}" ]]; then
        rm -f -- "$TEMP"
    fi
    if [[ "$status" == 0 ]]; then
        STAGE=verified
        write_status success || echo "Cannot save last successful backup status" >&2
    fi
    write_status attempt || echo "Cannot save backup attempt status" >&2
}
TEMP=''
trap finish_backup EXIT

RETENTION_DAYS="${BACKUP_RETENTION_DAYS:-14}"
DB_NAME="${POSTGRES_DB:-it_inventory}"
DB_USER="${BACKUP_POSTGRES_USER:-}"
if [[ -z "$DB_USER" && -f "$ROOT/.env" ]]; then
    DB_USER="$(sed -n 's/^BACKUP_POSTGRES_USER[[:space:]]*=[[:space:]]*//p' "$ROOT/.env" | tail -n 1 | tr -d "\"'" | xargs)"
fi
DB_USER="${DB_USER:-${POSTGRES_USER:-}}"
BACKUP_MODE="${BACKUP_MODE:-compose}"
if [[ -z "$DB_USER" && -f "$ROOT/.env" ]]; then
    DB_USER="$(sed -n 's/^POSTGRES_USER[[:space:]]*=[[:space:]]*//p' "$ROOT/.env" | tail -n 1 | tr -d "\"'" | xargs)"
fi
DB_USER="${DB_USER:-postgres}"

if [[ ! "$RETENTION_DAYS" =~ ^[1-9][0-9]*$ ]]; then
    echo "BACKUP_RETENTION_DAYS must be a positive integer" >&2
    exit 2
fi
if [[ "$DB_NAME" != "it_inventory" ]]; then
    echo "Refusing backup: expected production DB it_inventory, got '$DB_NAME'" >&2
    exit 2
fi
if [[ ! -r "$ROOT/.env" ]]; then
    echo "Required .env file is missing or unreadable; refusing incomplete backup" >&2
    exit 1
fi
if [[ ! "$DB_USER" =~ ^[A-Za-z_][A-Za-z0-9_]*$ ]]; then
    echo "Backup PostgreSQL role must be a simple role name" >&2
    exit 2
fi

STAGE=storage
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR"
exec 9>"$BACKUP_DIR/.backup.lock"
if ! flock -n 9; then
    trap - EXIT
    echo "Another PostgreSQL backup is already running" >&2
    exit 1
fi

STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
FINAL="$BACKUP_DIR/it_inventory_${STAMP}.dump"
TEMP="$FINAL.partial"

STAGE=dump
case "$BACKUP_MODE" in
    compose)
        docker compose exec -T postgres pg_dump -U "$DB_USER" -d "$DB_NAME" -Fc >"$TEMP"
        STAGE=verify
        docker compose exec -T postgres pg_restore --list <"$TEMP" >/dev/null
        ;;
    local)
        pg_dump --host="${POSTGRES_HOST:-/run/postgresql}" \
            --port="${POSTGRES_PORT:-5432}" --username="$DB_USER" \
            --dbname="$DB_NAME" --format=custom >"$TEMP"
        STAGE=verify
        pg_restore --list "$TEMP" >/dev/null
        ;;
    *)
        STAGE=config
        echo "BACKUP_MODE must be compose or local" >&2
        exit 2
        ;;
esac
if [[ ! -s "$TEMP" ]]; then
    echo "Backup is empty; refusing to publish it" >&2
    exit 1
fi
STAGE=storage
SIZE="$(stat -c %s "$TEMP")"
mv -- "$TEMP" "$FINAL"
chmod 600 "$FINAL"
STAGE=retention
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'it_inventory_*.dump' \
    -mtime "+$RETENTION_DAYS" -delete
find "$BACKUP_DIR" -maxdepth 1 -type f -name 'it_inventory_*.env.enc' \
    -mtime "+$RETENTION_DAYS" -delete
echo "Verified PostgreSQL backup: $FINAL"
echo "Keep .env and CHAT_KEY_ENCRYPTION_KEY in a separate protected secrets store; they are not included in this database dump."
