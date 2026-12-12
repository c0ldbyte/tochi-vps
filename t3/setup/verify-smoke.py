#!/usr/bin/env python3
"""Verify a fresh --t3 --smoke-test profile without contacting a model or Telegram."""

import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys

home = Path.home()
runtime = home / "tg-chief"
config = json.loads((runtime / "config.json").read_text())
selection = config["master_model_selection"]
thread = config["master_thread"]
env = {"HOME": str(home), "PATH": f"{home}/.local/bin:/usr/bin:/bin",
       "LC_ALL": "C.UTF-8", "T3CODE_TELEMETRY_ENABLED": "false", "DO_NOT_TRACK": "1"}


def require(condition, issue):
    if not condition:
        raise SystemExit(issue)


def run(command):
    result = subprocess.run(command, cwd=home, env=env, capture_output=True, text=True, timeout=90)
    require(result.returncode == 0, f"{Path(command[1]).name} failed")
    return result


require(os.geteuid() != 0, "Run as the service account")
require(not (runtime / ".private/token").exists(), "Only run against a fresh test profile")
require(not (home / ".config/tochi/profile.json").exists(), "A real profile already exists")
require(selection["instanceId"] == "codex", "Unexpected provider in the test profile")
result = run([sys.executable, str(home / "tochi-vps/t3/setup/bootstrap.py"),
              "--provider", selection["instanceId"], "--model", selection["model"]])
require(json.loads(result.stdout) == {"master_thread": thread, "project_id": config["master_project"],
                                      "master_model_selection": selection}, "Bootstrap changed the route")
probe = run([str(home / ".local/bin/node"), str(runtime / "t3-events.mjs"),
             "--probe", "--live-thread", thread, "--since", "1970-01-01T00:00:00Z"])
require("probe_complete" in probe.stderr and not probe.stdout.strip(), "Unexpected event stream")
db = sqlite3.connect((home / ".t3/userdata/statev2.sqlite").as_uri() + "?mode=ro", uri=True)
try:
    require(db.execute("SELECT project_id FROM projection_projects").fetchall() ==
            [(config["master_project"],)], "Expected one project")
    require(db.execute("SELECT thread_id, runtime_mode FROM orchestration_v2_projection_threads").fetchall()
            == [(thread, "approval-required")], "Expected one supervised thread")
    for table in ("orchestration_v2_projection_runs", "orchestration_v2_projection_messages"):
        require(db.execute(f"SELECT count(*) FROM {table}").fetchone()[0] == 0, f"Unexpected rows in {table}")
finally:
    db.close()
print("T3 bootstrap OK. One project, one supervised thread, no runs or messages.")
