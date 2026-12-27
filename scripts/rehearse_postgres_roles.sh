#!/usr/bin/env bash
# Read-only source dump; all privilege changes and app startup happen in disposable copies.
set -Eeuo pipefail
umask 077
APP=${INVENTORY_APP_CONTAINER:-it-inventory-app-1}
DB=${INVENTORY_POSTGRES_CONTAINER:-it-inventory-postgres-1}
W=$(mktemp -d "${TMPDIR:-/tmp}/inventory-role-rehearsal.XXXXXXXX")
suffix=$(openssl rand -hex 8)
NETWORK="inventory-role-rehearsal-$suffix"
TRIAL_DB="$NETWORK-db"
TRIAL_APP="$NETWORK-app"
TRIAL_BACKUP="$NETWORK-backup"
STAGE=preflight
NETWORK_CREATED=0
DB_CREATED=0
APP_CREATED=0
finish() {
    local rc=$?
    trap - EXIT
    # A timed-out docker run can leave a client container alive until the
    # daemon processes its signal. Remove only our uniquely named fixture.
    docker rm -fv "$TRIAL_BACKUP" >/dev/null 2>&1 || true
    if [[ $APP_CREATED == 1 ]]; then docker rm -fv "$TRIAL_APP" >/dev/null 2>&1 || true; fi
    if [[ $DB_CREATED == 1 ]]; then docker rm -fv "$TRIAL_DB" >/dev/null 2>&1 || true; fi
    if [[ $NETWORK_CREATED == 1 ]]; then docker network rm "$NETWORK" >/dev/null 2>&1 || true; fi
    rm -rf -- "$W"
    if [[ $rc != 0 ]]; then echo "Role rehearsal failed at $STAGE. No production roles, configuration or containers were changed." >&2; fi
    exit "$rc"
}
trap finish EXIT
[[ $(docker inspect --format '{{ index .Config.Labels "com.docker.compose.service" }}' "$APP") == app ]]
[[ $(docker inspect --format '{{ index .Config.Labels "com.docker.compose.service" }}' "$DB") == postgres ]]
project=$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.project" }}' "$APP")
[[ -n "$project" && "$project" == "$(docker inspect --format '{{ index .Config.Labels "com.docker.compose.project" }}' "$DB")" ]]
[[ $(docker inspect --format '{{.State.Running}}' "$APP") == true && $(docker inspect --format '{{.State.Running}}' "$DB") == true ]]
APP_IMAGE=$(docker inspect --format '{{.Image}}' "$APP")
PG_IMAGE=$(docker inspect --format '{{.Image}}' "$DB")
# A copy plus two custom-format dumps and restore WAL need substantial space.
# Only local daemon storage is supported; fail if it cannot be inspected.
DOCKER_ROOT=$(docker info --format '{{.DockerRootDir}}')
[[ -d "$DOCKER_ROOT" ]]
db_bytes=$(docker exec "$DB" sh -ec 'test "$POSTGRES_DB" = it_inventory; export PGPASSWORD="$POSTGRES_PASSWORD"; exec psql -U "$POSTGRES_USER" -d it_inventory -At -c "SELECT pg_database_size(current_database())"')
[[ "$db_bytes" =~ ^[0-9]+$ ]]
free_tmp=$(df -PB1 "$W" | awk 'END {print $4}')
free_docker=$(df -PB1 "$DOCKER_ROOT" | awk 'END {print $4}')
[[ "$free_tmp" =~ ^[0-9]+$ && "$free_docker" =~ ^[0-9]+$ ]]
need_tmp=$((2*db_bytes+268435456))
need_docker=$((3*db_bytes+536870912))
if [[ $(stat -c %d "$W") == "$(stat -c %d "$DOCKER_ROOT")" ]]; then
    [[ $free_tmp -gt $((need_tmp+need_docker)) ]] || { echo 'Not enough free disk for protected rehearsal.' >&2; exit 1; }
else
    [[ $free_tmp -gt $need_tmp && $free_docker -gt $need_docker ]] || { echo 'Not enough free disk for protected rehearsal.' >&2; exit 1; }
fi
PG_MEMORY=${REHEARSAL_PG_MEMORY:-1g}
APP_MEMORY=${REHEARSAL_APP_MEMORY:-1g}
CPUS=${REHEARSAL_CPUS:-1.5}
MAX_SECONDS=${REHEARSAL_STAGE_TIMEOUT:-1800}
[[ "$MAX_SECONDS" =~ ^[1-9][0-9]*$ ]]
docker run --rm --pull never --network none --read-only --entrypoint sh "$APP_IMAGE" -ec 'test -r /app/scripts/provision_postgres_roles.py'
# Synthetic credentials kept in private temporary env files (never argv or terminal).
admin_password=$(openssl rand -hex 32)
app_password=$(openssl rand -hex 32)
backup_password=$(openssl rand -hex 32)
cat > "$W/pg.env" <<EOF
POSTGRES_USER=rehearsal_admin
POSTGRES_PASSWORD=$admin_password
POSTGRES_DB=it_inventory
EOF
cat "$W/pg.env" > "$W/setup.env"
cat >> "$W/setup.env" <<EOF
POSTGRES_HOST=postgres
APP_POSTGRES_USER=inventory_app_rehearsal
APP_POSTGRES_PASSWORD=$app_password
BACKUP_POSTGRES_USER=inventory_backup_rehearsal
BACKUP_POSTGRES_PASSWORD=$backup_password
EOF
cat > "$W/app.env" <<EOF
POSTGRES_HOST=postgres
POSTGRES_USER=inventory_app_rehearsal
POSTGRES_PASSWORD=$app_password
POSTGRES_DB=it_inventory
SECRET_KEY=$(openssl rand -hex 32)
PASSWORD_VAULT_KEY=AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=
CHAT_KEY_ENCRYPTION_KEY=AQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQE=
INITIAL_ADMIN_PASSWORD=$(openssl rand -hex 24)
MONITOR_WATCHDOG=false
KKM_POLLER_ENABLED=false
MARKETING_PUBLISH_ENABLED=0
SESSION_COOKIE_SECURE=true
EOF
printf 'PGPASSWORD=%s\n' "$backup_password" > "$W/backup.env"
STAGE=dump
timeout "$MAX_SECONDS" docker exec "$DB" sh -ec 'test "$POSTGRES_DB" = it_inventory; export PGPASSWORD="$POSTGRES_PASSWORD"; exec pg_dump -U "$POSTGRES_USER" -d it_inventory -Fc' > "$W/source.dump" 2> "$W/dump.log"
[[ -s "$W/source.dump" ]]
echo 'Source dump obtained. Testing on a network-isolated copy only.'
STAGE=isolated_database
docker network create --internal "$NETWORK" >/dev/null
NETWORK_CREATED=1
docker run -d --pull never --memory "$PG_MEMORY" --cpus "$CPUS" --name "$TRIAL_DB" --network "$NETWORK" --network-alias postgres --env-file "$W/pg.env" "$PG_IMAGE" > /dev/null
DB_CREATED=1
for _ in $(seq 1 60); do
    if docker exec "$TRIAL_DB" pg_isready -h 127.0.0.1 -U rehearsal_admin -d it_inventory >/dev/null 2>&1; then break; fi
    sleep 1
done
docker exec "$TRIAL_DB" pg_isready -h 127.0.0.1 -U rehearsal_admin -d it_inventory >/dev/null
timeout "$MAX_SECONDS" docker exec -i "$TRIAL_DB" pg_restore --exit-on-error --single-transaction --no-owner --no-acl -U rehearsal_admin -d it_inventory < "$W/source.dump" > "$W/restore.log" 2>&1
STAGE=role_preview
# One-shot setup uses the exact installed app image, with no production network access.
setup=(docker run --rm --pull never --memory 256m --cpus 1 --network "$NETWORK" --read-only --env-file "$W/setup.env" --entrypoint python "$APP_IMAGE" /app/scripts/provision_postgres_roles.py)
"${setup[@]}" --check
STAGE=role_transfer
"${setup[@]}" --apply-existing
STAGE=app_startup
docker run -d --pull never --memory "$APP_MEMORY" --cpus "$CPUS" --name "$TRIAL_APP" --network "$NETWORK" --env-file "$W/app.env" \
    --security-opt no-new-privileges:true --cap-drop ALL "$APP_IMAGE" >/dev/null
APP_CREATED=1
for _ in $(seq 1 90); do
    if docker exec "$TRIAL_APP" python -c "from urllib.request import build_opener, ProxyHandler; o=build_opener(ProxyHandler({})); assert o.open('http://127.0.0.1:8000/healthz',timeout=3).status==200; assert o.open('http://127.0.0.1:8000/users/login',timeout=3).status==200" >/dev/null 2>&1; then break; fi
    [[ $(docker inspect --format '{{.State.Running}}' "$TRIAL_APP") == true ]]
    sleep 2
done
docker exec "$TRIAL_APP" python -c "from urllib.request import build_opener, ProxyHandler; o=build_opener(ProxyHandler({})); assert o.open('http://127.0.0.1:8000/healthz',timeout=3).status==200; assert o.open('http://127.0.0.1:8000/users/login',timeout=3).status==200" >/dev/null 2>&1
docker exec -i "$TRIAL_APP" python - <<'PY'
from config import config
from sqlalchemy import create_engine, text
with create_engine(config.SQLALCHEMY_DATABASE_URI).connect() as conn:
    row = conn.execute(text("SELECT current_user, rolsuper, rolcreatedb, rolcreaterole, rolreplication, rolbypassrls FROM pg_roles WHERE rolname=current_user")).one()
    assert tuple(row) == ('inventory_app_rehearsal', False, False, False, False, False)
PY
STAGE=restricted_backup
timeout "$MAX_SECONDS" docker run --rm --pull never --memory 512m --cpus 1 --name "$TRIAL_BACKUP" --network "$NETWORK" --env-file "$W/backup.env" --entrypoint pg_dump "$PG_IMAGE" \
    -h postgres -U inventory_backup_rehearsal -d it_inventory -Fc > "$W/restricted.dump" 2> "$W/backup.log"
[[ -s "$W/restricted.dump" ]]
docker exec -i "$TRIAL_DB" pg_restore --list < "$W/restricted.dump" >/dev/null
echo 'PASS: ownership transfer, app startup/login page, restricted database role and restricted pg_dump on isolated copy.'
echo 'Production unchanged. Separately protect verified recovery copies of real keys and files before any cutover.'
