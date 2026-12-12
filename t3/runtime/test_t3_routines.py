"""Offline T3 schedule contract. Never issue a token or connect to a server."""

import io
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

import t3_routines as routines


class RoutinesTest(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name)
        self.cfg = {"master_project": "project", "master_thread": "master", "timezone": "UTC",
                    "master_model_selection": {"instanceId": "codex", "model": "demo", "options": []}}
        self.spec = {"name": "Задача", "cron": "0 8 * * *", "brief": "Test"}
        self.tasks = []
        for name in ("CONF", "PRIVATE"):
            ctx = patch.object(routines, name, self.home)
            ctx.start()
            self.addCleanup(ctx.stop)
        ctx = patch.object(routines, "rpc", side_effect=self.rpc)
        ctx.start()
        self.addCleanup(ctx.stop)

    def rpc(self, method, payload):
        self.assertEqual(method, "scheduledTasks.upsert")
        self.tasks.append(payload)
        return {"task": {**payload, "nextRunAt": "2026-12-11T08:00:00Z" if payload["enabled"] else None}}

    def test_missing_credentials(self):
        with self.assertRaises(SystemExit):
            routines.configure("morning", self.spec, self.cfg, None, True)
        for name in ("profile.json", "owner_id", "token"):
            (self.home / name).touch()
        with self.assertRaises(SystemExit):
            routines.configure("mail", self.spec, self.cfg, None, True)
        self.assertFalse(self.tasks)

    def test_enable_pause_rebind_without_duplicates(self):
        for name in ("profile.json", "owner_id", "token"):
            (self.home / name).touch()
        start = routines.configure("morning", self.spec, self.cfg, None, True)
        self.assertEqual(start["createdBy"], "system")
        self.assertIn("tochi-linear --open", start["prompt"])
        self.assertNotIn("bb ", start["prompt"])
        self.assertEqual(routines.configure("morning", self.spec, self.cfg, start, True), start)
        pause = routines.configure("morning", self.spec, self.cfg, start, False)
        self.assertFalse(pause["enabled"])
        self.assertEqual(routines.configure("morning", self.spec, self.cfg, pause, False), pause)
        self.cfg["master_thread"] = "successor"
        resume = routines.configure("morning", self.spec, self.cfg, pause, True)
        self.assertEqual(resume["threadId"], "successor")
        self.assertEqual(resume["id"], start["id"])
        self.assertTrue(resume["requireExisting"])
        self.assertEqual(len(self.tasks), 3)

    def test_ignore_foreign_title_and_reject_id_collision(self):
        unrelated = {"id": "another", "title": "Tochi · Задача", "prompt": "other", "projectId": "project"}
        self.assertIsNone(routines.find([unrelated], "project", "morning"))
        unrelated["id"] = routines.task_id("project", "morning")
        with self.assertRaises(SystemExit):
            routines.find([unrelated], "project", "morning")
        self.assertFalse(self.tasks)

    def test_weekdays_and_local_timestamp(self):
        self.assertEqual(routines.schedule("0 10 * * 1-5")["weekdays"], [1, 2, 3, 4, 5])
        self.assertEqual(routines.schedule("0 19 * * 0")["weekdays"], [0])
        self.assertEqual(routines.schedule("0 17 * * 5")["weekdays"], [5])
        task = {"enabled": True, "schedule": routines.schedule("0 8 * * *"), "nextRunAt": "2026-12-11T07:00:00Z"}
        with redirect_stdout(io.StringIO()) as output:
            routines.describe("morning", self.spec, task, ZoneInfo("Europe/Berlin"))
        self.assertIn("11.12.2026 08:00", output.getvalue())
