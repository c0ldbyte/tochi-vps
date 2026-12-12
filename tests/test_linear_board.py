"""Offline first-run and reconfiguration tests for the BB and T3 setups."""
import contextlib
import io
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "setup"))
import linear_board as board
import wizard as w


TOKEN = "demo" + "_only_" * 4
ROTATED = "alternate" + "_only_" * 4


def response(teams=(), cursor=None, status=200, raw=None):
    rows = [{"key": key, "name": name} for key, name in teams]
    data = {"viewer": {"organization": {"urlKey": "example"}},
            "teams": {"nodes": rows, "pageInfo": {"hasNextPage": bool(cursor), "endCursor": cursor}}}
    reply = Mock(status=status)
    reply.read.return_value = raw if raw is not None else json.dumps({"data": data}).encode()
    return reply


class DiscoveryTests(unittest.TestCase):
    def setUp(self):
        self.connect = self.enterContext(patch.object(board.http.client, "HTTPSConnection"))
        self.http = self.connect.return_value

    def test_pagination_read_only_and_header_only_authorization(self):
        self.http.getresponse.side_effect = [
            response([("ABC", "First\nTeam"), ("bad <key>", "Ignore")], "next"),
            response([("DEV", "Example")]),
        ]
        space, teams = board.discover(TOKEN)
        self.assertEqual((space, teams), ("example", {"ABC": "FirstTeam", "DEV": "Example"}))
        self.assertEqual(self.connect.call_args.args[0], "api.linear.app")
        self.assertEqual(self.http.request.call_count, 2)
        for call, cursor in zip(self.http.request.call_args_list, (None, "next")):
            method, path, body, headers = call.args
            self.assertEqual((method, path), ("POST", "/graphql"))
            self.assertEqual(headers["Authorization"], TOKEN)
            self.assertNotIn(TOKEN.encode(), body)
            self.assertEqual(json.loads(body)["variables"]["after"], cursor)
            self.assertNotIn("mutation", json.loads(body)["query"].lower())
        self.http.close.assert_called_once()

    def test_invalid_tokens_never_reach_network(self):
        for token in ("", "bad", TOKEN + "\nfoo", TOKEN + " ", "x" * 201):
            with self.subTest(length=len(token)), self.assertRaises(board.BoardError):
                board.discover(token)
        self.connect.assert_not_called()

    def test_network_api_and_empty_results_are_not_printed(self):
        for result in [response(status=401), response(status=429), response(),
                       response(raw=json.dumps({"errors": [{"message": TOKEN}]}).encode()),
                       response(raw=b"not json"), response(raw=b'{"data":null}'), TimeoutError(TOKEN)]:
            self.http.getresponse.side_effect = [result]
            with self.subTest(result=type(result).__name__), self.assertRaises(board.BoardError) as caught:
                board.discover(TOKEN)
            self.assertNotIn(TOKEN, str(caught.exception))


class LocalBB:
    """Only the tested CLI commands exist. No subprocess and no account data."""
    def __init__(self):
        self.installed = False
        self.enabled = False
        self.source = board.SOURCE
        self.version = "0.8.1"
        self.settings = {"allowWrites": True, "agentWrites": "comment", "autoBind": True,
                         "spawnMovesStatus": True, "apiKey": {"set": False}}
        self.projects = [{"id": "proj_other", "kind": "git"}, {"id": "proj_personal", "kind": "personal"}]
        self.teams = [{"key": "DEV"}, {"key": "ABC"}]
        self.commands = []
        self.failing_command = None

    def __call__(self, *args):
        self.commands.append(args)
        if any(t in str(args) for t in [TOKEN, ROTATED]):
            raise AssertionError("Secret passed as an argument")
        if args[:2] == self.failing_command:
            raise w.SetupError("simulated failure")
        if args == ("plugin", "list", "--json"):
            row = {"id": "linear", "enabled": self.enabled, "source": self.source, "version": self.version,
                   "status": "needs-configuration" if self.enabled else "disabled"}
            return json.dumps({"plugins": [row] if self.installed else []})
        if args == ("plugin", "install", "--yes", board.SOURCE):
            self.installed = self.enabled = True
        elif args == ("plugin", "enable", "linear"):
            self.enabled = True
        elif args == ("plugin", "disable", "linear"):
            self.enabled = False
        elif args[:3] == ("plugin", "config", "linear"):
            if not self.enabled:
                raise w.SetupError("Disabled plugin has no settings")
            if args[3:] == ("--json",):
                return json.dumps({"values": self.settings})
            if args[3] != "set":
                raise AssertionError("Unexpected configuration operation")
            value = args[5]
            self.settings[args[4]] = json.loads(value) if value in ("true", "false") else value
        elif args == ("plugin", "reload", "linear"):
            self.settings["apiKey"] = {"set": (w.HOME / ".bb/plugins/linear/secrets/apiKey").exists()}
        elif args == ("plugin", "reload", "agents"):
            pass
        elif args == ("project", "list", "--include-personal", "--json"):
            return json.dumps(self.projects)
        elif args == ("linear", "teams", "--json"):
            return json.dumps({"teams": self.teams})
        elif args[:2] == ("linear", "issues"):
            return '{"issues":[]}'
        elif args[:2] not in {("linear", "bind"), ("linear", "refresh"), ("linear", "sync")}:
            raise AssertionError(f"Unexpected BB command: {args[:2]}")
        return ""


class BoardSetupTests(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for key, path in dict(HOME=home, CONF=home / ".config/tochi", PRIVATE=home / "tg-chief/.private",
                              AGENTS=home / ".bb/agents").items():
            self.enterContext(patch.object(w, key, path))
        self.cfg = w.CONF / "linear.json"
        self.key = home / ".bb/plugins/linear/secrets/apiKey"
        self.t3_key = w.PRIVATE / "linear_key"
        self.bb_profiles = [w.AGENTS / agent / "IDENTITY.md" for agent in ("tochi", "study")]
        self.t3_profiles = [home / "tochi-workspace/AGENTS.md", home / "tg-chief/tochi-role.md"]
        for path in self.bb_profiles + self.t3_profiles:
            w.write(path, "# My own profile\n")
        self.cli = LocalBB()
        self.enterContext(patch.object(w, "bb", side_effect=self.cli))
        self.enterContext(patch.object(board.http.client, "HTTPSConnection",
                                       side_effect=AssertionError("Unexpected network access")))
        self.output = self.enterContext(contextlib.redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(sys.stdin, "isatty", return_value=True))

    def tearDown(self):
        for key in (TOKEN, ROTATED):
            self.assertNotIn(key, self.output.getvalue())
            self.assertNotIn(key, str(self.cli.commands))
            for path in self.bb_profiles + self.t3_profiles + [self.cfg]:
                if path.exists():
                    self.assertNotIn(key, path.read_text())

    def connect(self, mode="read", engine="bb", key=TOKEN, team="DEV", workspace="example"):
        return board.connect(w, engine, mode, key, team, workspace)

    def interactive(self, answers, teams=None):
        with patch.object(board.getpass, "getpass", return_value=TOKEN), \
                patch.object(board, "discover", return_value=("example", teams or {"DEV": "Example"})), \
                patch("builtins.input", side_effect=answers):
            board.run(w, "bb", [])

    def test_default_read_mode_preserves_profiles_and_no_mutations(self):
        self.interactive(["", ""])
        self.assertEqual(self.key.read_text(), TOKEN)
        self.assertEqual(self.key.stat().st_mode & 0o777, 0o600)
        self.assertEqual(json.loads(self.cfg.read_text())["mode"], "read")
        self.assertFalse(self.cli.settings["allowWrites"])
        self.assertEqual(self.cli.settings["agentWrites"], "off")
        for name in ("autoBind", "spawnMovesStatus", "includeSubTeams", "threadMovesStatus",
                     "prTransitions", "linkBackComment"):
            self.assertFalse(self.cli.settings[name])
        self.assertIn(("linear", "bind", "DEV", "--project", "proj_personal", "--role", "read"),
                      self.cli.commands)
        for path in self.bb_profiles:
            self.assertTrue(path.read_text().startswith("# My own profile"))
            self.assertIn("https://linear.app/example/issue/DEV-42", path.read_text())
            self.assertNotIn("{{", path.read_text())
        for path in self.t3_profiles:
            self.assertEqual(path.read_text(), "# My own profile\n")

    def test_manage_only_after_binding_and_access_check(self):
        self.interactive(["abc", "2"], {"DEV": "Dev", "ABC": "Other"})
        self.assertEqual(json.loads(self.cfg.read_text())["team"], "ABC")
        actions = self.cli.commands
        bound = actions.index(("linear", "bind", "ABC", "--project", "proj_personal", "--role", "primary"))
        check = next(i for i, args in enumerate(actions) if args[:2] == ("linear", "issues"))
        enable = actions.index(("plugin", "config", "linear", "set", "allowWrites", "true"))
        self.assertLess(bound, check)
        self.assertLess(check, enable)
        self.assertEqual(self.cli.settings["agentWrites"], "full")
        self.assertTrue(self.cli.settings["allowWrites"])

    def test_bad_user_choices_and_noninteractive_are_refused_before_setup(self):
        for answers in [[""], ["ZZZ"], ["DEV", "3"]]:
            with self.subTest(answers=answers), self.assertRaises(board.BoardError):
                self.interactive(answers, {"DEV": "Dev", "ABC": "Other"})
        with patch.object(sys.stdin, "isatty", return_value=False), self.assertRaises(board.BoardError):
            board.run(w, "bb", [])
        self.assertEqual(self.cli.commands, [])
        self.assertFalse(self.key.exists())

    def test_repeated_setup_rotates_secret_keeps_edits_and_one_block(self):
        self.connect("manage")
        for path in self.bb_profiles:
            w.write(path, path.read_text() + "Extra user notes\n")
        self.connect("read", key=ROTATED)
        self.assertEqual(self.key.read_text(), ROTATED)
        self.assertFalse(self.cli.settings["allowWrites"])
        self.assertEqual(self.cli.commands.count(("plugin", "install", "--yes", board.SOURCE)), 1)
        for path in self.bb_profiles:
            text = path.read_text()
            self.assertIn("Extra user notes", text)
            self.assertEqual(text.count(board.START), 1)
            self.assertEqual(text.count(board.END), 1)
        with patch("builtins.input", side_effect=AssertionError("Must not ask on upgrade")):
            board.offer(w, "bb")

    def test_refuses_switching_workspace_and_team_before_touching_plugin(self):
        self.connect()
        before = self.cfg.read_bytes()
        self.cli.commands.clear()
        for change in ({"workspace": "different"}, {"team": "ABC"}, {"mode": "typo"}):
            with self.subTest(change=change), self.assertRaises(board.BoardError):
                self.connect(key=ROTATED, **change)
        self.assertEqual(self.cfg.read_bytes(), before)
        self.assertEqual(self.key.read_text(), TOKEN)
        self.assertEqual(self.cli.commands, [])

    def test_unrelated_configuration_and_other_workspace_are_protected(self):
        self.cli.installed = self.cli.enabled = True
        for field in ("apiKey", "apiKey2", "apiKey3", "apiKey4"):
            self.cli.settings[field] = {"set": True}
            with self.subTest(field=field), self.assertRaises(board.BoardError):
                self.connect()
            self.cli.settings[field] = {"set": False}
        self.cli.source = "path:/other"
        with self.assertRaises(board.BoardError):
            self.connect()
        self.assertFalse(self.key.exists())
        self.assertFalse(self.cfg.exists())
        self.assertFalse(any("set" in args for args in self.cli.commands))

    def test_unknown_or_ambiguous_team_no_stored_secret_or_writes(self):
        for rows in ([], [{"key": "DEV"}, {"key": "DEV"}]):
            self.cli.teams = rows
            with self.subTest(count=len(rows)), self.assertRaises(board.BoardError):
                self.connect("manage")
            self.assertFalse(self.key.exists())
            self.assertFalse(self.cfg.exists())
            self.assertFalse(self.cli.settings["allowWrites"])
            self.assertEqual(self.cli.settings["agentWrites"], "off")

    def test_no_personal_project(self):
        self.cli.projects = [{"kind": "git", "id": "other"}]
        with self.assertRaises(board.BoardError):
            self.connect()
        self.assertFalse(self.cfg.exists())
        self.assertFalse(self.key.exists())

    def test_wrong_disabled_plugin_is_never_enabled(self):
        self.cli.installed = True
        self.cli.source = "path:/other"
        with self.assertRaises(board.BoardError):
            self.connect()
        self.assertFalse(self.cli.enabled)
        self.assertNotIn(("plugin", "enable", "linear"), self.cli.commands)

    def test_partial_prompt_update_restores_config_and_profiles(self):
        self.connect(engine="t3")
        originals = {p: p.read_bytes() for p in [*self.t3_profiles, self.t3_key, self.cfg]}
        write = w.write
        def fail_second_role(path, value):
            if path == self.t3_profiles[1] and "режим manage" in value:
                raise OSError("simulated write error")
            write(path, value)
        with patch.object(w, "write", side_effect=fail_second_role), self.assertRaises(OSError):
            self.connect("manage", engine="t3", key=ROTATED)
        for path, original in originals.items():
            self.assertEqual(path.read_bytes(), original)

    def test_failed_upgrade_restores_existing_secret(self):
        self.connect()
        original = self.cfg.read_bytes()
        self.cli.failing_command = ("linear", "sync")
        with self.assertRaises((w.SetupError, board.BoardError)):
            self.connect("manage", key=ROTATED)
        self.assertEqual(self.cfg.read_bytes(), original)
        self.assertEqual(self.key.read_text(), TOKEN)
        self.assertFalse(self.cli.settings["allowWrites"])

    def test_off_and_reenable_preserve_local_content(self):
        self.connect("manage")
        board.run(w, "bb", ["off"])
        board.run(w, "bb", ["off"])
        self.assertFalse(self.key.exists())
        self.assertFalse(self.cli.enabled)
        self.assertFalse(self.cli.settings["allowWrites"])
        self.assertEqual(json.loads(self.cfg.read_text())["mode"], "off")
        for path in self.bb_profiles:
            self.assertEqual(path.read_text(), "# My own profile\n")
        self.connect()
        self.assertTrue(self.cli.enabled)
        self.assertIn(("plugin", "enable", "linear"), self.cli.commands)
        self.assertEqual(self.key.read_text(), TOKEN)

    def test_t3_no_bb_commands_or_agent_changes(self):
        self.connect("manage", "t3")
        self.assertEqual(self.t3_key.read_text(), TOKEN)
        self.assertEqual(self.t3_key.stat().st_mode & 0o777, 0o600)
        self.assertFalse(self.key.exists())
        for path in self.t3_profiles:
            self.assertIn("tochi-linear", path.read_text())
            self.assertNotIn("{{", path.read_text())
        board.run(w, "t3", ["status"])
        self.assertIn("example", self.output.getvalue())
        board.run(w, "t3", ["off"])
        self.assertFalse(self.t3_key.exists())
        self.assertEqual(self.cli.commands, [])
        for path in self.bb_profiles + self.t3_profiles:
            self.assertEqual(path.read_text(), "# My own profile\n")

    def test_optional_setup_failure_allows_installation_to_continue(self):
        with patch("builtins.input", return_value="yes"), patch.object(board.getpass, "getpass", return_value=TOKEN), \
                patch.object(board, "discover", side_effect=board.BoardError("API offline")):
            board.offer(w, "bb")
        self.assertFalse(self.key.exists())
        self.assertFalse(self.cfg.exists())
        self.assertEqual(self.cli.commands, [])


if __name__ == "__main__":
    unittest.main()
