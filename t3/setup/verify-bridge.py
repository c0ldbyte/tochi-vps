#!/usr/bin/env python3
"""Exercise the installed Telegram bridge, fake Bot API and T3 receipt on a fresh local profile."""
import json
import os
import shutil
import socket
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "t3/runtime"
sys.path.insert(0, str(ROOT / "setup"))
import t3_profile


def bootstrap(args):
    if Path(args[1]) != ROOT / "t3/setup/bootstrap.py":
        raise AssertionError("Unexpected setup command")
    return json.dumps({
        "master_thread": "test-master", "project_id": "test-project",
        "master_model_selection": {"model": "sample", "instanceId": "codex"},
    })


def install(home):
    runtime = home / "tg-chief"
    for sub in ("kb", "tochi-workspace", "tg-chief/.private", ".config/tochi", ".local/bin", ".t3/userdata"):
        (home / sub).mkdir(parents=True)
    for source in SOURCE.iterdir():
        if (source.is_file() and not source.name.startswith("test_")
                and (source.suffix in (".py", ".mjs") or source.name == "tg-send")):
            shutil.copyfile(source, runtime / source.name)
    (runtime / "tg-send").chmod(0o700)
    (home / ".local/bin/tg-send").symlink_to(runtime / "tg-send")
    (runtime / ".private/token").write_text("0:test-token")
    (runtime / ".private/owner_id").write_text("1")
    wizard = SimpleNamespace(HOME=home, ROOT=ROOT, CONF=home / ".config/tochi",
                             PROVIDERS={"1": ["codex"]}, write=Path.write_text, command=bootstrap)
    t3_profile.prepare(wizard, {"mode": "1", "tz": "Asia/Singapore", "name": "Demo"})
    with closing(sqlite3.connect(home / ".t3/userdata/statev2.sqlite")) as db:
        db.executescript("""
            CREATE TABLE orchestration_v2_projection_runs (
                run_id TEXT, thread_id TEXT, ordinal INT, status TEXT, payload_json TEXT
            );
            CREATE TABLE orchestration_v2_projection_messages (
                message_id TEXT, thread_id TEXT, run_id TEXT, role TEXT, created_at TEXT, payload_json TEXT
            );
        """)
    return runtime


class BridgeCheck(unittest.TestCase):
    def test_fresh_install(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="bridge-check-")))
        self.enterContext(patch.dict(os.environ, {
            "HOME": str(home), "LC_ALL": "C.UTF-8", "PYTHONDONTWRITEBYTECODE": "1",
            "PATH": f"{home}/.local/bin:{Path(sys.executable).parent}:/usr/bin:/bin",
        }, clear=True))
        self.enterContext(patch.object(socket.socket, "connect", side_effect=AssertionError("Network disabled")))
        runtime = install(home)
        self.assertEqual((home / ".config/tochi/t3-timezone").read_text().strip(), "TZ=Asia/Singapore")
        result = subprocess.run(["tg-send", "--dry-run", "Telegram test"], cwd=home, text=True,
                                capture_output=True, timeout=15, check=True)
        self.assertEqual(json.loads(result.stdout)[0]["data"]["chat_id"], 1)

        sys.path.insert(0, str(runtime))
        self.addCleanup(sys.path.remove, str(runtime))
        import bridge
        import notify
        import tglib

        self.assertEqual(str(bridge.LOCAL_TZ), "Asia/Singapore")
        self.assertEqual(bridge.NODE, str(home / ".local/bin/node"))
        self.assertEqual(bridge.T3, str(home / ".local/bin/t3"))
        self.assertEqual(bridge.ROUTINES_STATE, runtime / "routines/routines-state.json")
        self.assertFalse(tglib.CONFIG.get("allow_groups") or tglib.CONFIG.get("allow_guests"))
        self.assertFalse(bridge.tochi_app_enabled() or bridge.actions.tts_button_enabled())
        self.assertIn("не подключён", bridge.needs_report())
        config = notify.load_notifications()
        self.assertTrue(config["enabled"])
        self.assertEqual(config["node"], bridge.NODE)
        bridge.BOT.update({"id": 9, "username": "sample_test_bot"})
        calls = []

        def bot_api(method, data=None, *args, **kwargs):
            self.assertEqual(data["chat_id"], 1)
            calls.append(method)
            if method == "sendRichMessage":
                return {"ok": False, "error_code": 404, "description": "Unsupported method"}
            return {"ok": True, "result": {"message_id": 99, "chat": {"id": 1}}}

        def t3_send(command, *args, **kwargs):
            self.assertEqual(command, [bridge.T3, "thread", "send", "--json", "test-master", "-"])
            self.assertTrue(kwargs["input"].startswith("[Telegram · личка]"))
            return subprocess.CompletedProcess(command, 0, json.dumps({"delivery": "queued", "runId": "run"}))

        msg = {"chat": {"id": 1, "type": "private"}, "message_id": 12, "text": "hello", "from": {"id": 1}}
        with patch.object(tglib, "_raw_request", side_effect=bot_api), patch("subprocess.run", side_effect=t3_send):
            bridge.process_update({"message": {**msg, "text": "/start"}})
            bridge.pending_add("q", {"stage": "received", "chat": 1, "input": msg})
            bridge.work(msg, "hello", "q")
            state = bridge.load_pending()["q"]
            self.assertEqual((state["stage"], state["run_id"]), ("accepted", "run"))
            event = {
                "threadId": "test-master", "runId": "run", "input": "telegram", "status": "completed",
                "text": "answer", "completedAt": datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            }
            box = notify.Outbox()
            self.assertTrue(notify.accept(event, config, config["activatedAt"], box))
            self.assertFalse(notify.accept({**event, "input": "user"}, config, config["activatedAt"], box))
            box.enqueue(event, delay=0)
            self.assertTrue(box.dispatch(tglib.deliver_part, notify.notification_plan, "run"))
            self.assertFalse(box.dispatch(tglib.deliver_part, notify.notification_plan, "run"))
            self.assertEqual(calls.count("sendMessage"), 2)
            self.assertIn("sendRichMessage", calls)


if __name__ == "__main__":
    unittest.main()
