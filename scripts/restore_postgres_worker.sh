#!/usr/bin/env bash
# Internal worker. Production use ONLY inside the networkless disposable
# PostgreSQL container created by verify_postgres_restore.sh.
set -Eeuo pipefail
umask 077
export LC_ALL=C
MODE="${1:-}"
[[ "$#" -le 1 && ( -z "$MODE" || "$MODE" = --manifest ) ]] || exit 21
# Never inherit the production libpq target, authentication or PGDATA.
while IFS= read -r name; do
    [[ "$name" != PG* ]] || unset "$name"
done < <(compgen -e)
work="$(mktemp -d /tmp/inventory-restore.XXXXXXXX)" || exit 21
port=55439
owner=restore_owner
database=restore_verification
started=false
cleanup() {
    if [[ "$started" == true ]]; then
        pg_ctl -D "$work/data" -m immediate -w stop >/dev/null 2>&1 || true
    fi
    rm -rf -- "$work"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
# stdin is a single protected archive; neither it nor its contents are logged.
cat > "$work/archive.dump" || exit 20
[[ "$(head -c 5 "$work/archive.dump")" = PGDMP ]] || exit 20
pg_restore --list "$work/archive.dump" > "$work/toc" 2> "$work/error" || exit 20
# Even an accidental native execution must not expose restored data to local
# users through trust authentication. This is a newly generated rehearsal-only
# credential held in the private scratch directory, never a production key.
password="$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')" || exit 21
[[ "$password" =~ ^[a-f0-9]{64}$ ]] || exit 21
printf '%s\n' "$password" > "$work/password" || exit 21
initdb -D "$work/data" --username="$owner" --no-locale --encoding=UTF8 \
    --auth-local=reject --auth-host=scram-sha-256 --pwfile="$work/password" > "$work/log" 2>&1 || exit 21
rm -f -- "$work/password"
export PGPASSWORD="$password"
unset password
# Only the disposable container loopback has a listener; no Unix socket,
# no host network and no production address or configurable target.
pg_ctl -D "$work/data" -l "$work/server.log" -w -o "-c listen_addresses=127.0.0.1 -c unix_socket_directories= -p $port" start >> "$work/log" 2>&1 || exit 21
started=true
connect=(--host=127.0.0.1 --port="$port" --username="$owner")
createdb "${connect[@]}" "$database" >> "$work/log" 2>&1 || exit 21
pg_restore "${connect[@]}" --dbname="$database" --exit-on-error --single-transaction \
    --no-owner --no-acl --no-tablespaces --no-publications --no-subscriptions \
    "$work/archive.dump" > "$work/log" 2>&1 || exit 22
# Exact counts from COPY streams in the restored archive, independently
# compared with SELECT count(*) in the isolated database. No original server
# connection, row values, table names or credential material leave the worker.
tables=(users organizations roles permissions devices password_entries documents chat_message chat_attachment helpdesk_tickets kkm_registry_objects system_settings)
for table in "${tables[@]}"; do
    expected="$(pg_restore --file=- --data-only --schema=public --table="$table" --no-owner --no-acl "$work/archive.dump" 2> "$work/error" | \
        awk -v t="$table" '
            BEGIN { n=0; starts=0; ends=0; active=0 }
            active && $0 == "\\." { active=0; ends++; next }
            active { n++; next }
            index($0, "COPY public." t " (") == 1 && /FROM stdin;$/ { active=1; starts++ }
            END { if (starts != 1 || ends != 1 || active) exit 2; printf "%.0f\n", n }
        ')" || exit 23
    actual="$(psql "${connect[@]}" --dbname="$database" -XAt -v ON_ERROR_STOP=1 \
        -c "SELECT count(*) FROM public.$table" 2> "$work/error")" || exit 23
    [[ "$expected" =~ ^[0-9]+$ && "$actual" = "$expected" ]] || exit 23
    # An initialized production backup cannot have an empty users/role catalogue.
    case "$table" in users|roles|permissions) [[ "$actual" != 0 ]] || exit 23;; esac
done
printf 'verified:%s\n' "${#tables[@]}"

# For a full *same-bundle* recovery, return a restricted line-delimited JSON
# manifest ONLY to the caller's private scratch file. No plaintext secrets,
# document names, message texts or attachment contents are exported. The
# restored database is still in the disposable container at this point.
if [[ "$MODE" = --manifest ]]; then
    psql "${connect[@]}" --dbname="$database" -XAt -v ON_ERROR_STOP=1 2> "$work/error" <<'SQL' || exit 24
SELECT json_build_object('kind','document','path',filepath,'size',filesize) FROM public.doc_versions;
SELECT json_build_object('kind','password_file','path',file_path,'size',file_size) FROM public.password_attachments;
SELECT json_build_object('kind','helpdesk','path',storage_key,'size',size_bytes) FROM public.helpdesk_attachments;
SELECT json_build_object('kind','marketing_file','path',storage_key,'size',size_bytes,'sha256',sha256,'media_kind',kind) FROM public.marketing_asset_versions;
SELECT json_build_object('kind','screenshot','path',filename,'size',file_size) FROM public.article_screenshots;
SELECT json_build_object('kind','avatar','path',avatar,'id',id) FROM public.users WHERE COALESCE(avatar,'') <> '';
SELECT json_build_object('kind','time_photo','path',photo) FROM (SELECT check_in_photo AS photo FROM public.tt_records UNION ALL SELECT check_out_photo FROM public.tt_records) AS photos WHERE COALESCE(photo,'') <> '';
SELECT json_build_object('kind','vault','token',password_encrypted) FROM public.password_entries;
SELECT json_build_object('kind','vault','token',old_password_encrypted) FROM public.password_history;
SELECT json_build_object('kind','vault','token',lk_password_encrypted) FROM public.providers WHERE COALESCE(lk_password_encrypted,'') <> '';
SELECT json_build_object('kind','vault','token',password_encrypted) FROM public.guest_wifi WHERE COALESCE(password_encrypted,'') <> '';
SELECT json_build_object('kind','vault','token',license_key_encrypted) FROM public.software_cubes WHERE COALESCE(license_key_encrypted,'') <> '';
SELECT json_build_object('kind','vault','token',password_encrypted) FROM public.bruteforce_results WHERE COALESCE(password_encrypted,'') <> '';
SELECT json_build_object('kind','vault','token',pin_code_encrypted) FROM public.tt_employees WHERE COALESCE(pin_code_encrypted,'') <> '';
SELECT json_build_object('kind','vault','token',token) FROM (SELECT api_key_encrypted AS token FROM public.social_platforms UNION ALL SELECT api_secret_encrypted FROM public.social_platforms UNION ALL SELECT access_token_encrypted FROM public.social_platforms UNION ALL SELECT token_secret_encrypted FROM public.social_platforms) AS secrets WHERE COALESCE(token,'') <> '';
SELECT json_build_object('kind','kkm','token',encrypted_data,'id',object_id) FROM public.kkm_registry_objects;
SELECT json_build_object('kind','mfa','token',secret_encrypted,'id',user_id) FROM public.mfa_credentials;
SELECT json_build_object('kind','chat','token',private_key_encrypted,'public_key',public_key,'fingerprint',fingerprint) FROM public.chat_identity;
SELECT json_build_object('kind','marketing_token','token',encrypted_token) FROM public.marketing_publishers WHERE mode='auto';
SELECT json_build_object('kind','chat_attachment','valid',
  a.uploaded_chunks=a.chunk_count AND a.size_bytes>0 AND
  a.chunk_count=(a.size_bytes+262143)/262144 AND
  (SELECT count(*)=a.chunk_count AND COALESCE(bool_and(c.chunk_index>=0 AND c.chunk_index<a.chunk_count AND octet_length(c.ciphertext)=LEAST(262144,a.size_bytes-c.chunk_index::bigint*262144)+40),FALSE)
   FROM public.chat_attachment_chunk c WHERE c.attachment_id=a.id)
) FROM public.chat_attachment a WHERE a.complete IS TRUE;
SQL
    printf '%s\n' manifest-end
fi
