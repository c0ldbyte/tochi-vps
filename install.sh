#!/usr/bin/env bash
# Run on the destination VPS from a trusted checkout.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 022
cd "$(dirname "$0")"
die() { echo "$*" >&2; exit 1; }
[[ $EUID == 0 ]] || die 'Нужны права для установки службы. Запустите sudo bash install.sh'
engine=bb
smoke=no
for arg in "$@"; do
    case "$arg" in
        --t3) engine=t3 ;;
        --smoke-test) smoke=yes ;;
        *) die 'Использование: sudo bash install.sh [--t3] [--smoke-test]' ;;
    esac
done
[[ -d /run/systemd/system && -f /etc/os-release ]] || die 'Нужен VPS с Ubuntu 24.04 и systemd.'
. /etc/os-release
[[ $ID == ubuntu && $VERSION_ID == 24.04 ]] || die 'Установщик рассчитан на Ubuntu 24.04 LTS.'
[[ $(uname -m) =~ ^(aarch64|x86_64)$ ]] || die 'Нужен x86_64 или arm64.'
[[ $smoke == yes || -t 0 ]] || die 'Нужен интерактивный терминал. При входе по SSH используйте ssh -t.'
export DEBIAN_FRONTEND=noninteractive
echo '1/4  Системные зависимости'
apt-get update -qq
apt-get install -y -qq ca-certificates curl git python3 python3-venv xz-utils build-essential tzdata
user=tochi
home=/home/tochi
mark=/etc/tochi-vps-installed
engine_file=/etc/tochi-vps-engine
if [[ -f $mark ]]; then
    installed=bb
    if [[ -f $engine_file ]]; then installed=$(cat "$engine_file"); fi
    [[ $installed == "$engine" ]] || die "Здесь уже установлен $installed. Для $engine используйте отдельный чистый VPS."
fi
if [[ ! -f $mark ]]; then
    if id "$user" >/dev/null 2>&1 || getent group "$user" >/dev/null || [[ -e $home || -L $home ]]; then
        die 'Пользователь, группа или каталог tochi уже существует. Нужен чистый сервер.'
    fi
    for f in /usr/local/bin/tochi /etc/systemd/system/tochi{.service,-*.service,-*.timer,-*.path}; do
        [[ ! -e $f && ! -L $f ]] || die "Конфликт с $f"
    done
    python3 - "$engine" <<'PY'
import socket, sys
ports = (3774,) if sys.argv[1] == "t3" else (38886, 38887)
for port in ports:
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
    [[ $smoke == no ]] || die 'Проверка с нуля допустима только на чистом сервере.'
fi
as_user() {
    (cd "$home" && runuser -u "$user" -- env -i HOME="$home" USER="$user" LOGNAME="$user" \
        PATH="$home/.local/bin:$PATH" LC_ALL=C.UTF-8 TERM="${TERM:-xterm}" BB_TELEMETRY=0 "$@")
}
echo "$engine" > "$engine_file"
echo "2/4  Node.js, $engine и провайдеры"
if [[ $engine == t3 && -e /etc/systemd/system/tochi-t3.service ]]; then
    systemctl stop tochi-notify-reload.path tochi-{rotate,health,queue,model-failover,linear-journal,routines-rotate,weekly-audit}.timer
    systemctl stop tochi-bridge.service tochi-notify.service
    systemctl stop tochi-t3.service
fi
as_user mkdir -p tochi-vps
# Copy only source files. No home directory, git history or local config.
files=(setup/{wizard.py,prepare.sh,linear_board.py,t3_profile.py} prompts/*.md prompts/routines.json bin/{tg-send,mail-read,mail-watch,watchdog})
if [[ $engine == bb ]]; then
    files+=(bb-plugins/bb-plugin-*/{package.json,package-lock.json,tsconfig.json,server.ts,src/*.ts})
else
    files+=(t3/setup/bootstrap.py t3/runtime/{*.py,*.mjs,routines/*.py,tg-send,tg-flow,tg-stage,tg-widget,tochi-memory,claude-memory})
fi
tar -cf - "${files[@]}" | as_user tar --no-same-owner --no-same-permissions -xf - -C tochi-vps
as_user bash tochi-vps/setup/prepare.sh "$engine"
echo '3/4  Установка служб'
install -m 0755 setup/launcher /usr/local/bin/tochi
install -m 0644 systemd/tochi-mail-watch.{service,timer} /etc/systemd/system/
if [[ $engine == bb ]]; then
    install -m 0644 systemd/tochi{.service,-watchdog.timer,-watchdog.service} /etc/systemd/system/
    server=tochi.service
else
    install -m 0644 t3/setup/tochi-t3.service t3/systemd/tochi-* /etc/systemd/system/
    server=tochi-t3.service
fi
systemctl daemon-reload
systemctl enable "$server"
systemctl restart "$server"
echo '4/4  Настройка помощника'
if [[ $smoke == yes ]]; then
    /usr/local/bin/tochi smoke
    exit
fi
/usr/local/bin/tochi setup
if [[ $engine == bb ]]; then
    systemctl enable --now tochi-watchdog.timer
else
    # Apply the local timezone to the scheduler and verify the configured thread.
    systemctl restart tochi-t3.service
    /usr/local/bin/tochi verify-t3
    systemctl enable tochi-bridge.service tochi-notify.service
    systemctl restart tochi-notify.service tochi-bridge.service
    systemctl enable --now tochi-notify-reload.path tochi-{rotate,health,queue,model-failover,linear-journal,routines-rotate,weekly-audit}.timer
    systemctl is-active --quiet tochi-bridge.service
    systemctl is-active --quiet tochi-notify.service
fi
echo 'Готово. Проверить состояние можно командой sudo tochi status'
