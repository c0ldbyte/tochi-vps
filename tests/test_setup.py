import contextlib
import io
import json
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "setup"))
import wizard as w


def update(uid=42, text="/start challenge", **kwargs):
    return {"update_id": 8, "message": {"text": text, "from": {"id": uid, "is_bot": False},
                                        "chat": {"id": uid, "type": "private"}, **kwargs}}


class WizardTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for key, path in {"PRIVATE": "private", "CONF": "conf", "MAIL": "mail.json",
                          "PROFILE": "profile.json", "AGENTS": "agents"}.items():
            ctx = patch.object(w, key, self.root / path)
            ctx.start()
            self.addCleanup(ctx.stop)

    def test_exact_private_pair_only(self):
        self.assertEqual(w.match_owner(update(), "challenge"), 42)
        for bad in (update(text="/start"), update(text="/start other"), update(uid=-3),
                    update(chat={"type": "group", "id": 42}), update(chat={"type": "private", "id": 8}),
                    update(forward_origin={"type": "user"}), update(**{"from": {"id": 42, "is_bot": True}}), {}):
            self.assertIsNone(w.match_owner(bad, "challenge"))

    @patch("wizard.secrets.token_urlsafe", return_value="challenge")
    @patch("wizard.api", side_effect=[{}, [update(100, text="/start"), update()], []])
    def test_no_first_visitor_binding(self, api, _):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            self.assertEqual(w.pair("hidden-token", "example"), 42)
        self.assertNotIn("hidden-token", out.getvalue())
        self.assertEqual(api.call_args.kwargs["offset"], 9)

    @patch("wizard.secrets.token_urlsafe", return_value="challenge")
    @patch("wizard.api", side_effect=[{}, [update()]])
    def test_owner_cannot_be_replaced(self, *_):
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(w.SetupError):
            w.pair("hidden-token", "example", existing=43)

    @patch("wizard.api", return_value={"url": "https://example.org/"})
    def test_does_not_take_over_webhook(self, api):
        with self.assertRaises(w.SetupError):
            w.pair("fake", "example")
        api.assert_called_once_with("fake", "getWebhookInfo")

    @patch("wizard.getpass.getpass", return_value="123456:" + "fake" * 8)
    @patch("wizard.api", return_value={"username": "example"})
    @patch("wizard.pair", return_value=42)
    def test_private_files_and_resume(self, pair, *_):
        self.assertEqual(w.telegram(), "example")
        self.assertEqual(w.telegram(), "example")
        pair.assert_called_once()
        for name in ("owner_id", "token"):
            self.assertEqual((w.PRIVATE / name).stat().st_mode & 0o777, 0o600)

    @patch("builtins.input", side_effect=["imap.example.org", "demo"])
    @patch("wizard.getpass.getpass", return_value="fake")
    @patch("wizard.command", side_effect=w.SetupError("offline"))
    def test_broken_mail_preserves_previous(self, *_):
        w.write(w.MAIL, "previous")
        with self.assertRaises(w.SetupError):
            w.mail_setup()
        self.assertEqual(w.MAIL.read_text(), "previous")

    def test_preserve_profile_and_prompt(self):
        w.write(w.PROFILE, json.dumps({"tz": "UTC"}))
        w.identity("tochi", w.profile(), "Test")
        path = w.AGENTS / "tochi/IDENTITY.md"
        self.assertIn("UTC", path.read_text())
        self.assertNotIn("{{", path.read_text())
        w.write(path, "edited")
        w.identity("tochi", w.profile(), "Test")
        self.assertEqual(path.read_text(), "edited")

    @patch("builtins.input", side_effect=["1", "../../etc/invalid"])
    def test_invalid_timezone(self, *_):
        with contextlib.redirect_stdout(io.StringIO()), self.assertRaises(w.SetupError):
            w.profile()

    @patch("wizard.bb", return_value='[{"id":"fallback"}]')
    def test_fallback_model(self, *_):
        self.assertEqual(w.choose_model("codex"), "fallback")

    def test_routines_not_enabled_by_setup(self):
        with patch("wizard.bb", side_effect=['[{"kind":"personal","id":"demo"}]', '[]']) as bb:
            with contextlib.redirect_stdout(io.StringIO()):
                w.routines([])
            self.assertEqual(bb.call_count, 2)
            self.assertEqual(bb.call_args.args[:2], ("automation", "list"))


if __name__ == "__main__":
    unittest.main()
