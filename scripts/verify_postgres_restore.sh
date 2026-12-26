#!/usr/bin/env bash
# Run from a trusted host on its existing Docker installation. No production
# writes, credentials, mounts, published ports or network access for the restore.
set -Eeuo pipefail
umask 077
export LC_ALL=C
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
BACKUP_DIR="${BACKUP_DIR:-$ROOT/backups}"
STATUS_DIR="${BACKUP_STATUS_DIR:-$ROOT/backup-status}"
TIMEOUT="${RESTORE_TIMEOUT_SECONDS:-3600}"
MEMORY="${RESTORE_MEMORY_MIB:-1024}"
SCRATCH="${RESTORE_SCRATCH_MIB:-768}"
MODE="${1:-}"
[[ "$#" -le 1 && ( -z "$MODE" || "$MODE" = --storage-only ) ]] || { echo 'Usage: verify_postgres_restore.sh [--storage-only]' >&2; exit 2; }
mkdir -p -m 755 "$STATUS_DIR"
exec 9>"$STATUS_DIR/.restore.lock"
flock -n 9 || { echo 'A restore/status verification is already running' >&2; exit 1; }
private="$(mktemp -d)"
STAGE=config
SIZE=0
BACKUP_TIME=0
TABLES=0

publish() {
    local name="$1" content="$2" tmp
    tmp="$(mktemp "$STATUS_DIR/.restore-status.XXXXXXXX")" || return 1
    if ! printf '%s\n' "$content" > "$tmp" || ! chmod 644 "$tmp" || ! mv -f -- "$tmp" "$STATUS_DIR/$name.json"; then
        rm -f -- "$tmp"
        return 1
    fi
}
cleanup() {
    local rc=$? cid=''
    trap - EXIT
    if [[ -r "$private/container.cid" ]]; then
        read -r cid < "$private/container.cid" || true
        if [[ "$cid" =~ ^[a-f0-9]{64}$ ]]; then
            # Only the ID created by this invocation, not the production container.
            timeout 30 docker rm -f "$cid" >/dev/null 2>&1 || true
        fi
    fi
    rm -rf -- "$private"
    if [[ "$MODE" != --storage-only ]]; then
        local report
        report="$(printf '{"time":%s,"backup_time":%s,"bytes":%s,"stage":"%s","tables":%s}' "$(date -u +%s)" "$BACKUP_TIME" "$SIZE" "$STAGE" "$TABLES")"
        if [[ "$rc" = 0 && "$STAGE" = restored ]]; then
            publish restore-success "$report" || rc=1
        fi
        publish restore-attempt "$report" || rc=1
        [[ "$rc" = 0 ]] || echo "Restore rehearsal failed at stage: $STAGE" >&2
    fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

# A running existing PostgreSQL container is used ONLY to identify a local
# exact image and report filesystem space; no SQL, secrets or volumes copied.
CONTAINER="${RESTORE_POSTGRES_CONTAINER:-}"
if [[ -z "$CONTAINER" ]]; then
    CONTAINER="$(timeout 15 docker compose ps -q postgres 2>/dev/null || true)"
fi
IMAGE=''
if [[ "$CONTAINER" =~ ^[A-Za-z0-9][A-Za-z0-9_.-]*$ ]]; then
    IMAGE="$(timeout 15 docker inspect --type container --format '{{.Image}}' "$CONTAINER" 2>/dev/null || true)"
fi
# Only fixed metadata from df (KiB). No filesystem paths appear in the report.
space() {
    awk 'NR==2 && $2 ~ /^[0-9]+$/ && $4 ~ /^[0-9]+$/ && $2 > 0 && $4 <= $2 {
            printf "%.0f %.0f\n", $2*1024, $4*1024; valid=1
         } END { if (!valid) exit 1 }'
}
backup_total=null; backup_free=null; postgres_total=null; postgres_free=null
if result="$(df -Pk -- "$BACKUP_DIR" 2>/dev/null | space)"; then
    read -r backup_total backup_free <<< "$result"
fi
if [[ "$IMAGE" =~ ^sha256:[a-f0-9]{64}$ ]] && \
    result="$(timeout 15 docker exec "$CONTAINER" sh -ec 'test -n "$PGDATA"; exec df -Pk -- "$PGDATA"' 2>/dev/null | space)"; then
    read -r postgres_total postgres_free <<< "$result"
fi
publish storage "$(printf '{"time":%s,"backup_total":%s,"backup_free":%s,"postgres_total":%s,"postgres_free":%s}' "$(date -u +%s)" "$backup_total" "$backup_free" "$postgres_total" "$postgres_free")"
if [[ "$MODE" = --storage-only ]]; then
    [[ "$backup_total" != null && "$postgres_total" != null ]] || { echo 'Storage report incomplete' >&2; exit 1; }
    echo 'Storage report updated'; exit 0
fi

[[ "$TIMEOUT" =~ ^[1-9][0-9]{1,4}$ && "$TIMEOUT" -ge 60 && "$TIMEOUT" -le 86400 ]] || exit 2
[[ "$MEMORY" =~ ^[1-9][0-9]{2,4}$ && "$MEMORY" -ge 512 && "$MEMORY" -le 8192 ]] || exit 2
[[ "$SCRATCH" =~ ^[1-9][0-9]{2,4}$ && "$SCRATCH" -ge 128 && "$SCRATCH" -le $(( MEMORY - 256 )) ]] || exit 2
[[ "$IMAGE" =~ ^sha256:[a-f0-9]{64}$ ]] || { echo 'Set RESTORE_POSTGRES_CONTAINER to the existing PostgreSQL container' >&2; exit 2; }
STAGE=isolation
# Override the official image's VOLUME with a bounded tmpfs too, so no
# anonymous writable PostgreSQL volume can use the host production disk.
volume_paths="$(timeout 15 docker image inspect --format '{{range $k, $_ := .Config.Volumes}}{{$k}}{{println}}{{end}}' "$IMAGE" 2>/dev/null)" || exit 21
volumes=()
while IFS= read -r path; do
    case "$path" in
        '') ;;
        /var/lib/postgresql|/var/lib/postgresql/data) volumes+=(--tmpfs "$path:rw,nosuid,nodev,noexec,size=16m,mode=0700");;
        *) echo 'Unexpected image volume; refusing rehearsal' >&2; exit 21;;
    esac
done <<< "$volume_paths"
STAGE=archive
# Cooperate with backup_postgres.sh; select only a complete timestamped archive.
[[ -d "$BACKUP_DIR" ]] || exit 20
exec 8>"$BACKUP_DIR/.backup.lock"
flock -sn 8 || { echo 'Backup is in progress; retry later' >&2; exit 1; }
archive=''
shopt -s nullglob
for file in "$BACKUP_DIR"/it_inventory_????????T??????Z.dump; do
    [[ -f "$file" && ! -L "$file" && -r "$file" && -s "$file" ]] || continue
    [[ "${file##*/}" =~ ^it_inventory_([0-9]{8})T([0-9]{6})Z\.dump$ ]] || continue
    archive="$file"
done
[[ -n "$archive" ]] || { echo 'No complete protected archive found' >&2; exit 20; }
[[ "${archive##*/}" =~ ^it_inventory_([0-9]{4})([0-9]{2})([0-9]{2})T([0-9]{2})([0-9]{2})([0-9]{2})Z\.dump$ ]] || exit 20
parsed_time="$(date -u -d "${BASH_REMATCH[1]}-${BASH_REMATCH[2]}-${BASH_REMATCH[3]} ${BASH_REMATCH[4]}:${BASH_REMATCH[5]}:${BASH_REMATCH[6]}" +%s)" || exit 20
[[ "$parsed_time" -gt 0 && "$parsed_time" -le $(( $(date -u +%s) + 60 )) ]] || exit 20
BACKUP_TIME="$parsed_time"
perms="$(stat -c '%a' "$archive")"
[[ "$perms" =~ ^[0-7]{3,4}$ ]] && (( (8#$perms & 077) == 0 )) || { echo 'Archive permissions must exclude group and other' >&2; exit 20; }
archive_size="$(stat -c %s "$archive")"
[[ "$archive_size" =~ ^[1-9][0-9]*$ ]] || exit 20
SIZE="$archive_size"
[[ "$SIZE" -le $(( SCRATCH * 1024 * 1024 )) ]] || { echo 'Archive exceeds configured isolated scratch limit' >&2; exit 20; }
before="$(stat -c '%d:%i:%s:%y:%z' "$archive")"
STAGE=isolation
# The code is passed as a literal argument and the archive via stdin. No bind
# mount, Docker socket, production env or network; cap CPU, memory and processes.
set +e
result="$(timeout -k 30 "$TIMEOUT" docker run --rm --pull=never --cidfile "$private/container.cid" \
    --network none --cap-drop ALL --security-opt no-new-privileges:true --user postgres \
    --cpus 1 --memory "${MEMORY}m" --memory-swap "${MEMORY}m" --pids-limit 128 --read-only \
    --tmpfs "/tmp:rw,nosuid,nodev,noexec,size=${SCRATCH}m,mode=1777" "${volumes[@]}" \
    --entrypoint /bin/bash -i "$IMAGE" \
    -c "$(cat "$ROOT/scripts/restore_postgres_worker.sh")" < "$archive" 2> "$private/docker.log")"
rc=$?
set -e
case "$rc" in
    0) ;;
    20) STAGE=archive; exit 20;;
    21) STAGE=isolation; exit 21;;
    22) STAGE=restore; exit 22;;
    23) STAGE=counts; exit 23;;
    *) exit "$rc";;
esac
[[ "$result" =~ ^verified:([0-9]{1,3})$ ]] || exit 22
TABLES="${BASH_REMATCH[1]}"
[[ "$TABLES" = 12 ]] || exit 23
[[ "$before" = "$(stat -c '%d:%i:%s:%y:%z' "$archive")" ]] || { STAGE=archive; exit 20; }
STAGE=restored
echo 'Isolated PostgreSQL restore and 12 archived table counts verified'
