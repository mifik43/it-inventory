#!/usr/bin/env bash
set -euo pipefail

# Generate a local development certificate for this machine's LAN address.
# Private keys remain under certs-local/, which is excluded from Git.
host="${1:-192.168.0.156}"
cert_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)/certs-local"

if ! command -v openssl >/dev/null 2>&1; then
    echo "Ошибка: для создания сертификата требуется openssl." >&2
    exit 1
fi

mkdir -p "$cert_dir"
chmod 700 "$cert_dir"

openssl req -x509 -nodes -days 365 -newkey rsa:3072 \
    -keyout "$cert_dir/lan-dev-key.pem" \
    -out "$cert_dir/lan-dev-cert.pem" \
    -subj "/CN=$host" \
    -addext "subjectAltName=IP:$host" \
    -addext "keyUsage=digitalSignature,keyEncipherment" \
    -addext "extendedKeyUsage=serverAuth"

chmod 600 "$cert_dir/lan-dev-key.pem"
chmod 644 "$cert_dir/lan-dev-cert.pem"

printf '\nСертификат: %s\nКлюч:       %s\n' \
    "$cert_dir/lan-dev-cert.pem" "$cert_dir/lan-dev-key.pem"
printf 'Добавьте в локальный .env:\nPUBLIC_ORIGIN=https://%s:8000\nSESSION_COOKIE_SECURE=true\nTLS_CERT_FILE=%s\nTLS_KEY_FILE=%s\n' \
    "$host" "$cert_dir/lan-dev-cert.pem" "$cert_dir/lan-dev-key.pem"
printf '\nПерезапустите приложение и откройте https://%s:8000.\n' "$host"
printf 'Это самоподписанный сертификат разработки: браузеры покажут предупреждение, пока ему не доверяют. Не используйте его в production.\n'