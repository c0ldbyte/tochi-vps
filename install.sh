#!/usr/bin/env bash
# Run on the destination VPS from a trusted checkout.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 022
cd "$(dirname "$0")"
die() { echo "$*" >&2; exit 1; }
[[ $EUID == 0 ]] || die 'Нужны права для установки службы. Запустите sudo bash install.sh'
[[ $# == 0 || ($# == 1 && $1 == --smoke-test) ]] || die 'Использование: sudo bash install.sh [--smoke-test]'
[[ -d /run/systemd/system && -f /etc/os-release ]] || die 'Нужен VPS с Ubuntu 24.04 и systemd.'
. /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 ]] || die 'Установщик рассчитан на Ubuntu 24.04 LTS.'
[[ $(uname -m) =~ ^(aarch64|x86_64)$ ]] || die 'Нужен x86_64 или arm64.'
[[ $# != 0 || -t 0 ]] || die 'Нужен интерактивный терминал. При входе по SSH используйте ssh -t.'
export DEBIAN_FRONTEND=noninteractive
echo '1/4  Системные зависимости'
apt-get update -qq
apt-get install -y -qq ca-certificates curl git python3 python3-venv xz-utils build-essential tzdata
user=tochi
home=/home/tochi
mark=/etc/tochi-vps-installed
if [[ ! -f $mark ]]; then
    if id "$user" >/dev/null 2>&1 || getent group "$user" >/dev/null || [[ -e $home || -L $home ]]; then
        die 'Пользователь, группа или каталог tochi уже существует. Нужен чистый сервер.'
    fi
    for f in /usr/local/bin/tochi /etc/systemd/system/tochi{.service,-watchdog.{timer,service}}; do
        [[ ! -e $f && ! -L $f ]] || die "Конфликт с $f"
    done
    python3 - <<'PY'
import socket
for port in (38886, 38887):
    with socket.socket() as s:
        try:
            s.bind(('127.0.0.1', port))
        except OSError:
            raise SystemExit(f'Порт {port} уже занят. Используйте отдельный VPS.')
PY
    useradd --create-home --user-group --home-dir "$home" --shell /bin/bash "$user"
    chmod 700 "$home"
    id -u "$user" > "$mark"
else
    [[ $(id -u "$user") == "$(cat "$mark")" && $(getent passwd "$user" | cut -d: -f6) == "$home" && ! -L $home ]] || die 'Учётная запись tochi изменилась.'
    [[ $# == 0 ]] || die 'Проверка с нуля допустима только на чистом сервере.'
fi
as_user() {
    (cd "$home" && runuser -u "$user" -- env -i HOME="$home" USER="$user" LOGNAME="$user" \
        PATH="$home/.local/bin:$PATH" LC_ALL=C.UTF-8 TERM="${TERM:-xterm}" BB_TELEMETRY=0 "$@")
}
echo '2/4  Node.js, BB, провайдеры и плагины'
as_user mkdir -p tochi-vps
# No git history, local state, build output or secrets enter the installation.
tar -cf - setup/{wizard.py,prepare.sh} prompts/*.md prompts/routines.json bin/{tg-send,mail-read,watchdog} \
    bb-plugins/bb-plugin-*/{package.json,package-lock.json,tsconfig.json,server.ts,src/*.ts} |
    as_user tar --no-same-owner --no-same-permissions -xf - -C tochi-vps
as_user bash tochi-vps/setup/prepare.sh
echo '3/4  Служба BB'
install -m 0755 setup/launcher /usr/local/bin/tochi
install -m 0644 systemd/tochi{.service,-watchdog.timer,-watchdog.service} /etc/systemd/system/
systemctl daemon-reload
systemctl enable tochi.service
systemctl restart tochi.service
echo '4/4  Настройка помощника'
if [[ ${1:-} == --smoke-test ]]; then
    /usr/local/bin/tochi smoke
    exit
fi
/usr/local/bin/tochi setup
systemctl enable --now tochi-watchdog.timer
echo 'Готово. Проверить состояние можно командой sudo tochi status'
