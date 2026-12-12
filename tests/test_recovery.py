"""Recovery must preserve a user's own role, current route, notes and private options."""
from contextlib import redirect_stdout
from io import StringIO
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "setup"))
import wizard as w


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(redirect_stdout(StringIO()))
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for field, relative in dict(HOME=".", PRIVATE="tg-chief/.private", CONF=".config/tochi",
                                    AGENTS=".bb/agents", PROFILE=".config/tochi/profile.json").items():
            self.enterContext(patch.object(w, field, root / relative))
        w.PRIVATE.mkdir(parents=True)
        (w.HOME / "tochi-workspace").mkdir()
        self.details = {"mode": "1", "name": "Demo", "tz": "UTC"}
        self.config = w.PRIVATE.parent / "config.json"
        self.route = {"master_thread": "demo", "project_id": "project",
                      "master_model_selection": {"instanceId": "codex", "model": "demo"}}
        self.mock_cli = self.enterContext(patch.object(w, "command", return_value=json.dumps(self.route)))

    def test_clean_profile_no_secrets_and_no_external_actions(self):
        w.t3_profile.setup(w, True)
        self.assertEqual(len(self.mock_cli.mock_calls), 1)
        for filename in ("token", "owner_id", "linear_key"):
            self.assertFalse((w.PRIVATE / filename).exists())
        cfg = json.loads(self.config.read_text())
        self.assertFalse(cfg["model_failover"]["enabled"])
        self.assertFalse(cfg["flow_enabled"])
        self.assertTrue(cfg["tg_send_guard"])
        self.assertEqual(self.config.stat().st_mode & 0o777, 0o600)
        self.assertEqual((w.CONF / "t3-timezone").read_text(), "TZ=UTC\n")

    def test_reinstall_reuses_route_and_keeps_user_edits(self):
        w.t3_profile.prepare(w, self.details)
        for path in [w.HOME / "tochi-workspace/AGENTS.md", w.HOME / "kb/active-context.md"]:
            w.write(path, "User notes")
        cfg = json.loads(self.config.read_text())
        w.write(self.config, json.dumps({**cfg, "queue_merge": False, "master_thread": "successor"}))
        self.route["master_thread"] = "successor"
        self.route["master_model_selection"] = {"instanceId": "claudeAgent", "model": "demo"}
        self.mock_cli.return_value = json.dumps(self.route)
        w.t3_profile.prepare(w, {**self.details, "mode": "3"})
        self.assertIn("claude", self.mock_cli.call_args.args[0])
        cfg = json.loads(self.config.read_text())
        self.assertEqual(cfg["master_thread"], "successor")
        self.assertEqual(cfg["master_model_selection"]["instanceId"], "claudeAgent")
        self.assertFalse(cfg["queue_merge"])
        self.assertEqual((w.HOME / "kb/active-context.md").read_text(), "User notes")
        self.assertEqual((w.HOME / "tochi-workspace/AGENTS.md").read_text(), "User notes")

    def test_missing_route_fails_before_bootstrap(self):
        w.write(self.config, "{}")
        with self.assertRaises(w.SetupError):
            w.t3_profile.prepare(w, self.details)
        self.mock_cli.assert_not_called()

    def test_bb_upgrade_keeps_local_role_and_adds_handoff_once(self):
        w.write(w.CONF / "tochi.initialized", "1\n")
        role = w.AGENTS / "tochi/IDENTITY.md"
        w.write(role, "# Custom\n")
        for _ in range(2):
            w.identity("tochi", self.details, "Demo")
        self.assertTrue(role.read_text().startswith("# Custom"))
        self.assertEqual(role.read_text().count("<!-- tochi-handoff -->"), 1)

    def test_reserved_mail_alias_rejected_before_password(self):
        with self.assertRaises(w.SetupError):
            w.mail_setup("default")
        self.mock_cli.assert_not_called()
