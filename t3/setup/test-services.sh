#!/usr/bin/env bash
# Run only on the disposable Ubuntu runner after the credential-free bootstrap.
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_ENVIRONMENT:-} == github-hosted ]]
rt=/home/tochi/tg-chief
priv=$rt/.private
override=/run/systemd/system/tochi-bridge.service.d
sudo -Hu tochi python3 - <<'PY'
from pathlib import Path
import os
os.umask(0o077)
home = Path.home()
if (home / ".config/tochi/profile.json").exists():
    raise SystemExit("Expected smoke installation")
for name, value in (("token", "0:test-token"), ("owner_id", "1")):
    with (home / "tg-chief/.private" / name).open("x") as f:
        f.write(value)
PY
sudo install -o tochi -g tochi -m 0600 t3/setup/test-polling.py "$rt/test-polling.py"
sudo mkdir -p "$override"
sudo tee "$override/ci.conf" >/dev/null <<'UNIT'
[Service]
PrivateNetwork=yes
ExecStart=
ExecStart=/usr/bin/python3 -u /home/tochi/tg-chief/test-polling.py
Restart=no
UNIT
sudo systemctl daemon-reload
sudo systemctl start tochi-notify.service tochi-bridge.service tochi-notify-reload.path tochi-rotate.timer
for i in {1..30}; do
    if sudo test -e "$priv/mock-ok" && sudo test -e "$priv/delivery.sqlite"; then break; fi
    sleep 1
done
sudo test -e "$priv/mock-ok"
sudo test -e "$priv/delivery.sqlite"
sudo systemctl is-active tochi-notify.service
sudo systemctl is-active tochi-bridge.service
sudo systemctl start tochi-weekly-audit.service tochi-linear-journal.service
sudo -Hu tochi python3 -B "$rt/watchdog.py" --dry-run | tee "$RUNNER_TEMP/queue"
grep -q '^getUpdates ok' "$RUNNER_TEMP/queue"
sudo -Hu tochi python3 -B "$rt/health_watchdog.py" --dry-run | tee "$RUNNER_TEMP/health"
for name in svc:tochi-bridge.service svc:tochi-notify.service svc:tochi-rotate.timer http:t3 delivery:receipts; do
    grep -Fq "ok $name " "$RUNNER_TEMP/health"
done
before=$(sudo systemctl show tochi-notify -p InvocationID --value)
sudo -Hu tochi touch "$priv/notify-restart"
for i in {1..25}; do
    after=$(sudo systemctl show tochi-notify -p InvocationID --value)
    if [[ -n $after && $after != "$before" ]] && sudo systemctl is-active --quiet tochi-notify; then break; fi
    sleep 1
done
[[ -n $after && $before != "$after" ]]
sudo systemctl is-active tochi-notify.service
sudo systemctl stop tochi-rotate.timer tochi-notify-reload.path tochi-notify.service tochi-bridge.service
