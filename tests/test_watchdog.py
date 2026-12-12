"""Offline checks for the systemd timer. No BB session or live Telegram API."""

import contextlib
import importlib.machinery
import importlib.util
import io
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


loader = importlib.machinery.SourceFileLoader(
    "watchdog", str(Path(__file__).resolve().parents[1] / "bin/watchdog")
)
watchdog = importlib.util.module_from_spec(importlib.util.spec_from_loader("watchdog", loader))
loader.exec_module(watchdog)
NOW = 1735689600  # 2025-01-01 00:00 UTC
STAMP = "2025-01-01T00:00:00.000Z"
STATUS = (
    "enabled: true\n"
    f"last poll ok: {STAMP}\n"
    "outbox: pending 1, failed 0\n"
    "last error: DO_NOT_FORWARD\n"
)


class StatusTest(unittest.TestCase):
    def test_status_and_cutoff(self):
        check = watchdog.telegram_issues
        self.assertEqual(check(STATUS, NOW + 600), set())
        self.assertEqual(check(STATUS, NOW + 601), {"poll"})
        self.assertEqual(check(STATUS.replace(STAMP, "never"), NOW), {"poll"})
        self.assertEqual(check(STATUS.replace("true", "false"), NOW), {"disabled"})
        self.assertEqual(check(STATUS.replace("failed 0", "failed 2"), NOW + 800), {"poll", "outbox"})
        self.assertEqual(check(STATUS.replace(STAMP, "2025-01-01T02:00:00+02:00"), NOW), set())

    def test_invalid_output(self):
        for bad in [None, "", "last error: DO_NOT_FORWARD", STATUS.replace(STAMP, "invalid"),
                    STATUS.replace("failed 0", "failed ?")]:
            self.assertEqual(watchdog.telegram_issues(bad, NOW), {"status"})

    def test_failed_process_output_never_used(self):
        with patch.object(watchdog.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 1, stdout="DO_NOT_FORWARD")
            self.assertIsNone(watchdog.run("bb"))
            self.assertIs(run.call_args.kwargs["stderr"], subprocess.DEVNULL)
            for exc in (subprocess.TimeoutExpired("bb", 1, output="DO_NOT_FORWARD"), OSError()):
                run.side_effect = exc
                self.assertIsNone(watchdog.run("bb"))


class TickTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.enterContext(patch.dict(os.environ, HOME=temp.name))
        self.sender = self.home / ".local/bin/tg-send"
        self.sender.parent.mkdir(parents=True)
        self.sender.touch(mode=0o700)
        self.state = self.home / ".local/state/tochi/watchdog.json"
        self.services = {"tochi.service": True}
        self.calls = []
        self.sent = []
        self.status = STATUS
        self.send_ok = True
        self.disk = SimpleNamespace(total=100 * 1024**3, free=10 * 1024**3)
        self.space = self.enterContext(patch.object(watchdog.shutil, "disk_usage", return_value=self.disk))
        self.enterContext(patch.object(watchdog, "run", self.mock_command))

    def mock_command(self, *args, stdin=None, **kwargs):
        self.calls.append(args)
        if args[0] == "systemctl":
            _, action, quiet, unit = args
            self.assertEqual(quiet, "--quiet")
            if action == "is-enabled":
                return "" if unit in self.services else None
            self.assertEqual(action, "is-active")
            return "" if self.services.get(unit) else None
        if args[0] == self.sender:
            self.assertEqual(args[1:3], ("--plain", "--request-id"))
            self.assertEqual(args[-1], "-")
            self.sent.append((args[3], stdin))
            return "" if self.send_ok else None
        self.assertEqual(args, (self.home / ".local/bin/bb", "tochi-telegram", "status"))
        return self.status

    def tick(self, seconds=0):
        output = io.StringIO()
        with patch.object(watchdog.time, "time", return_value=NOW + seconds), \
                contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            self.assertEqual(watchdog.main(), 0)
        self.assertNotIn("DO_NOT_FORWARD", output.getvalue() + str(self.sent))
        if self.state.exists():
            self.assertNotIn("DO_NOT_FORWARD", self.state.read_text())
            self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
        return output.getvalue().strip()

    def test_optional_service_and_initial_silence(self):
        self.assertEqual(self.tick(), "ok")
        self.assertFalse(self.sent)
        self.space.assert_called_once_with(self.home)
        self.assertNotIn(("systemctl", "is-active", "--quiet", "tochi-tg.service"), self.calls)
        self.services["tochi-tg.service"] = False
        self.assertEqual(self.tick(), "search")
        self.services["tochi-tg.service"] = True
        self.assertEqual(self.tick(), "ok")
        self.assertEqual(len(self.sent), 2)

    def test_bb_stopped_skips_cli_and_sends_once(self):
        self.services["tochi.service"] = False
        self.assertEqual(self.tick(), "bb")
        self.assertEqual(self.tick(300), "bb")
        self.assertNotIn((self.home / ".local/bin/bb", "tochi-telegram", "status"), self.calls)
        self.assertEqual(len(self.sent), 1)
        self.services["tochi.service"] = True
        self.tick(300)
        self.tick(301)
        self.assertEqual(len(self.sent), 2)
        self.assertIn("снова", self.sent[-1][1])

    def test_changing_counts_and_ages_do_not_spam(self):
        self.status = STATUS.replace("failed 0", "failed 1")
        self.disk.free = 3 * 1024**3
        self.assertEqual(self.tick(900), "disk outbox poll")
        self.disk.free = 2 * 1024**3
        self.status = self.status.replace("failed 1", "failed 20")
        self.tick(1800)
        self.assertEqual(len(self.sent), 1)
        self.status = STATUS
        self.tick(1800)
        self.assertEqual(len(self.sent), 2)

    def test_retry_uses_same_id_and_backoff(self):
        self.send_ok = False
        self.status = STATUS.replace(STAMP, "never")
        self.tick()
        self.tick(300)
        self.assertEqual(len(self.sent), 1)
        self.send_ok = True
        self.tick(600)
        self.tick(900)
        self.assertEqual(len(self.sent), 2)
        self.assertEqual(self.sent[0], self.sent[1])

    def test_no_recovery_for_an_unreported_incident(self):
        self.send_ok = False
        self.status = None
        self.tick()
        self.send_ok = True
        self.status = STATUS
        self.tick(300)
        self.assertEqual(len(self.sent), 1)
        self.status = None
        self.tick(600)
        self.assertNotEqual(self.sent[0][0], self.sent[-1][0])

    def test_missing_sender_does_not_trigger_phantom_recovery(self):
        self.sender.unlink()
        self.assertIn("sender", self.tick())
        self.sender.touch(mode=0o700)
        self.assertEqual(self.tick(300), "ok")
        self.assertFalse(self.sent)


if __name__ == "__main__":
    unittest.main()
