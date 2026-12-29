#!/usr/bin/env bash
# Optional launcher around the existing verified production updater.
# Install as ~/update-inventory.sh, after copying old launcher to
# ~/update-inventory-core.sh. Do not execute as root.
set -Eeuo pipefail
umask 077
core="${INVENTORY_UPDATE_CORE:-$HOME/update-inventory-core.sh}"
iface=wg0
mode=
uuid=
restore=0
keepalive_pid=
die() { printf 'ОСТАНОВЛЕНО: %s\n' "$*" >&2; exit 1; }
[[ $EUID -ne 0 ]] || die 'Запускайте обычным пользователем, не sudo.'
[[ -f "$core" && -x "$core" && ! "$core" -ef "$0" ]] || die "Не найден исходный обновлятор: $core"
command -v flock >/dev/null || die 'Не установлен flock.'
mkdir -p "$HOME/.local/state/it-inventory-updates"
exec 9>"$HOME/.local/state/it-inventory-updates/wg-launch.lock"
flock -n 9 || die 'Другое обновление уже запущено.'
active() { ip link show dev "$iface" >/dev/null 2>&1; }
dns_ok() { timeout 12 getent ahostsv4 github.com >/dev/null 2>&1; }
flush() { if command -v resolvectl >/dev/null; then sudo resolvectl flush-caches || true; fi; }
vpn_down() {
    case "$mode" in
      systemd) sudo systemctl stop "wg-quick@$iface.service";;
      nm) sudo nmcli connection down uuid "$uuid";;
      quick) sudo wg-quick down "$iface";;
      *) return 1;;
    esac
}
vpn_up() {
    case "$mode" in
      systemd) sudo systemctl start "wg-quick@$iface.service";;
      nm) sudo nmcli connection up uuid "$uuid";;
      quick) sudo wg-quick up "$iface";;
      *) return 1;;
    esac
}
cleanup() {
    local rc=$?
    trap - EXIT INT TERM HUP
    if ((restore)); then
        printf 'Восстанавливаю WireGuard %s…\n' "$iface"
        if ! active; then
            if ! vpn_up; then
                printf 'ОШИБКА: VPN не восстановлен! Проверьте %s вручную.\n' "$iface" >&2
                exit 70
            fi
        fi
        if ! active; then printf 'ОШИБКА: интерфейс VPN не появился.\n' >&2; exit 70; fi
        flush
        printf 'WireGuard снова включён.\n'
    fi
    if [[ -n "$keepalive_pid" ]]; then kill "$keepalive_pid" 2>/dev/null || true; fi
    exit "$rc"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
trap 'exit 129' HUP
# Only touch VPN if it's currently up and GitHub DNS really fails.
# This leaves a working VPN (and any VPN originally down) unchanged.
if ! dns_ok; then
    active || die 'GitHub DNS недоступен, но wg0 уже выключен.'
    [[ -z "${SSH_CONNECTION:-}${SSH_CLIENT:-}${SSH_TTY:-}" ]] || die 'Не отключаю VPN из SSH-сеанса; запустите на локальной консоли.'
    sudo -v || die 'Нужны права для временного отключения VPN.'
    # The candidate build can take longer than the ordinary sudo timeout.
    # Refresh the already granted terminal ticket only while this invocation lives.
    owner=$$
    (while kill -0 "$owner" 2>/dev/null; do sleep 45; kill -0 "$owner" 2>/dev/null || break; sudo -n -v >/dev/null 2>&1 || break; done) </dev/null >/dev/null 2>&1 &
    keepalive_pid=$!
    if systemctl is-active --quiet "wg-quick@$iface.service"; then
        mode=systemd
    elif command -v nmcli >/dev/null && uuid="$(nmcli -g GENERAL.CON-UUID device show "$iface" 2>/dev/null)" && [[ "$uuid" =~ ^[0-9a-fA-F-]{36}$ ]]; then
        mode=nm
    elif command -v wg-quick >/dev/null && sudo test -f "/etc/wireguard/$iface.conf"; then
        mode=quick
    else
        die 'Не удалось определить, как управляется wg0. VPN не изменён.'
    fi
    printf 'DNS GitHub недоступен через VPN; временно отключаю %s (%s).\n' "$iface" "$mode"
    restore=1
    vpn_down || die 'Не удалось отключить VPN.'
    if active; then die 'Интерфейс wg0 остался активным.'; fi
    flush
    dns_ok || die 'DNS GitHub не восстановился даже без VPN.'
fi
# Existing updater remains responsible for Git, CI, backup, trial migrations,
# health checks and rollback. Never bypass these checks or reimplement them here.
"$core" "$@"
