"""Create a fresh T3 profile. No user history or bot identity is in the checkout."""
from datetime import datetime, timezone
import json
import sys
import time

MODELS = {"codex": ("codex", "gpt-6.1-sol"), "claude-code": ("claude", "claude-opus-5-5")}


def prepare(w, details):
    engine, model = MODELS[w.PROVIDERS[details["mode"]][0]]
    base = w.HOME / "tg-chief"
    (base / "inbox").mkdir(mode=0o700, exist_ok=True)
    path = base / "config.json"
    stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    if path.exists():
        config = json.loads(path.read_text())
        if not config.get("master_thread") or not config.get("master_project"):
            raise w.SetupError("Неполный конфиг T3. Проверьте ~/tg-chief/config.json пользователя tochi.")
    raw = w.command([sys.executable, str(w.ROOT / "t3/setup/bootstrap.py"),
                     "--provider", engine, "--model", model])
    bootstrap = json.loads(raw)
    if not path.exists():
        config = {
            "model_failover": {"enabled": False, "fallback": None},
            "t3_bin": str(w.HOME / ".local/bin/t3"), "inbox_dir": str(base / "inbox"),
            "timezone": details["tz"], "queue_merge": True, "queue_alert_after_sec": 300,
            "progress_after_sec": 60, "progress_every_sec": 60, "progress_private_after_sec": 12,
            "fast_dialog": True, "flow_enabled": False, "flow_frozen": True, "flow_since": stamp,
            "status_widget_live": False, "rich_replies": True, "rich_streaming": False,
            "seen_tracking": False, "tts_button": False, "transcribe_enabled": False,
            "tochi_app_enabled": False, "wa_enabled": False, "tg_send_guard": True,
            "tg_send_allowed_threads": [], "routines_state_file": str(base / "routines/routines-state.json"),
            "compact_prompt": ["reply_copy", "style", "questions", "fast_dialog"],
        }
    config.update(master_thread=bootstrap["master_thread"], master_project=bootstrap["project_id"],
                  master_model_selection=bootstrap["master_model_selection"], timezone=details["tz"])
    w.write(path, json.dumps(config, indent=2))
    w.write(w.CONF / "t3-timezone", "TZ=" + details["tz"] + "\n")
    notifications = base / "notifications.json"
    if not notifications.exists():
        w.write(notifications, json.dumps({
            "enabled": True, "node": str(w.HOME / ".local/bin/node"), "since": stamp, "activatedAt": stamp,
            "exclude_thread_ids": [], "skip_inputs": ["user"], "live_thread_events": True,
            "live_since": stamp, "replace_progress_with_final": True, "master_telegram_only": True,
            "delivery_fallback_after": 600, "delivery_allowlist": True, "delivery_allowlist_since": stamp,
            "delegated_private_since": stamp, "service_finals_since": stamp
        }, indent=2))
    for path in (base / "tochi-role.md", w.HOME / "tochi-workspace/AGENTS.md"):
        if not path.exists():
            prompt = (w.ROOT / "prompts/t3.md").read_text()
            w.write(path, prompt.replace("{{timezone}}", details["tz"]).replace("{{name}}", details["name"] or "владелец"))
    for filename in ("decisions-log.md", "active-context.md"):
        path = w.HOME / "kb" / filename
        if not path.exists():
            w.write(path, (w.ROOT / "prompts" / filename).read_text())
    print("T3 настроен. Основная модель:", config["master_model_selection"]["model"])


def status(w):
    for service in ("tochi-t3", "tochi-bridge", "tochi-notify", "tochi-rotate.timer"):
        import subprocess
        r = subprocess.run(["systemctl", "is-active", service], capture_output=True, text=True, timeout=10)
        print(service, r.stdout.strip() or "unknown")
    heartbeat = w.PRIVATE / "getupdates.heartbeat"
    if heartbeat.exists():
        print("Последний вызов Telegram, секунд назад:", int(time.time() - heartbeat.stat().st_mtime))
    if (w.PRIVATE.parent / "config.json").exists():
        cfg = json.loads((w.PRIVATE.parent / "config.json").read_text())
        print("Модель T3:", cfg["master_model_selection"]["model"])


def setup(w, smoke):
    if smoke:
        if w.PROFILE.exists() or (w.PRIVATE / "token").exists():
            raise w.SetupError("Тестовая установка требует пустого профиля.")
        details = {"mode": "1", "name": "Demo", "tz": "UTC"}
    else:
        if not sys.stdin.isatty():
            raise w.SetupError("Запустите установщик в интерактивном терминале.")
        details = w.profile()
        for provider in dict.fromkeys(w.PROVIDERS[details["mode"]]):
            w.login(provider)
        username = w.telegram()
        w.offer_mail()
        w.write(w.PROFILE, json.dumps(details, ensure_ascii=False))
    prepare(w, details)
    if not smoke:
        w.linear_board.offer(w, "t3")
        w.command(["tg-send", "Точи подключён к T3. После окончания установки напишите «Давай настроим тебя под меня»."])
        print(f"Бот https://t.me/{username}. Дождитесь запуска службы.")
