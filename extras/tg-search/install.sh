#!/usr/bin/env bash
# Run from an administrator-owned checkout after the main Tochi setup.
set -euo pipefail
export PATH=/usr/sbin:/usr/bin:/sbin:/bin
umask 022
die() { echo "$*" >&2; exit 1; }
[[ $EUID == 0 ]] || die 'Запустите sudo bash extras/tg-search/install.sh'
base=$(cd -- "$(dirname -- "$0")" && pwd)
app=/opt/tochi-tg
state=/var/lib/tochi-tg
home=$(getent passwd tochi | cut -d: -f6) || die 'Сначала установите Tochi.'
[[ $(id -gn tochi) == tochi ]] || die 'Нужна отдельная группа tochi.'
codex="$home/.local/bin/codex"
[[ -x "$codex" ]] || die "Не найден $codex. Сначала установите Codex."
as_tochi() {
    runuser -u tochi -- env -i HOME="$home" USER=tochi PATH="$home/.local/bin:/usr/local/bin:$PATH" "$@"
}
cd /
owner=$(as_tochi head -c 64 "$home/tg-chief/.private/owner_id")
[[ $owner =~ ^[1-9][0-9]{0,15}$ ]] || die 'Сначала привяжите владельца Telegram к боту.'
if ! getent passwd tochi-tg >/dev/null; then
    useradd --system --user-group --no-create-home --home-dir "$state" --shell /usr/sbin/nologin tochi-tg
fi
[[ $(getent passwd tochi-tg | cut -d: -f6,7) == "$state:/usr/sbin/nologin" ]] || die 'Конфликт пользователя tochi-tg.'
install -d -m 0700 -o tochi-tg -g tochi-tg "$state"
install -d -m 0755 "$app"
install -m 0644 "$base"/{login.py,daemon.py,server.py,requirements.txt} "$app/"
if ! dpkg-query -W -f='${Status}' python3-venv 2>/dev/null | grep -q 'install ok installed'; then
    apt-get update
    apt-get install -y python3-venv
fi
python3 -m venv "$app/venv"
py="$app/venv/bin/python"
"$py" -Im pip --isolated install --disable-pip-version-check --no-input --no-cache-dir -r "$app/requirements.txt"
"$py" -Im pip check
runuser -u tochi-tg -- env -i HOME="$state" PATH="$PATH" BOT_OWNER_ID="$owner" "$py" -IB "$app/login.py"
install -m 0644 "$base/tochi-tg.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable tochi-tg.service
systemctl restart tochi-tg.service
for i in {1..45}; do
    if [[ -S /run/tochi-tg/search.sock ]]; then break; fi
    sleep 1
done
[[ -S /run/tochi-tg/search.sock ]] || die 'Проверьте sudo systemctl status tochi-tg.service'
cd "$app"
as_tochi "$py" -B -c 'import asyncio, server; assert asyncio.run(server.tg_accounts())["default"] == "owner"'
as_tochi "$codex" mcp add tg-search -- "$py" -IB "$app/server.py"
echo 'Поиск подключён. Откройте новый сеанс Codex и проверьте инструмент tg_accounts.'
