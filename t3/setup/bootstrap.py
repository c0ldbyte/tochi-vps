#!/usr/bin/env python3
"""Create the local T3 project and master thread without dispatching a message."""

import argparse
import fcntl
import http.client
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time
from uuid import NAMESPACE_URL, uuid4, uuid5

VERSION = "0.1.14-nightly.20261203.5677"
HOME = Path.home()
WORKSPACE = HOME / "tochi-workspace"
RUNTIME = HOME / "tg-chief"
DATA = HOME / ".t3/userdata"
T3 = HOME / ".local/bin/t3"
NODE = HOME / ".local/bin/node"
HOST, PORT = "127.0.0.1", 3774


class SetupError(Exception):
    pass


def run(args, *, stdin="", timeout=20):
    # T3 outputs can contain access tokens, conversation data or pairing links.
    # Neither the raw CLI output nor subprocess exceptions belong in the journal.
    result = subprocess.run(
        args, cwd=WORKSPACE, input=stdin, text=True, capture_output=True, timeout=timeout,
        env={
            "HOME": str(HOME), "PATH": f"{HOME}/.local/bin:/usr/local/bin:/usr/bin:/bin",
            "LC_ALL": "C.UTF-8", "T3CODE_HOME": str(HOME / ".t3"),
            "T3CODE_TELEMETRY_ENABLED": "false", "DO_NOT_TRACK": "1", "NO_COLOR": "1",
        },
    )
    if result.returncode:
        raise SetupError(f"Ошибка локальной команды {Path(args[0]).name} {Path(args[1]).name}. "
                         "Проверьте службу tochi-t3 и версию T3.")
    return result.stdout.strip()


def wait_for_server():
    deadline = time.monotonic() + 90
    while time.monotonic() < deadline:
        try:
            info = json.loads((DATA / "server-runtime.json").read_text())
            if (info.get("serverVersion") != VERSION or info.get("host") != HOST
                    or info.get("port") != PORT or info.get("origin") != f"http://{HOST}:{PORT}"):
                raise SetupError("Ожидается локальная служба T3 указанной версии на 127.0.0.1:3774.")
            client = http.client.HTTPConnection(HOST, PORT, timeout=2)
            try:
                client.request("GET", "/.well-known/t3/environment")
                reply = client.getresponse()
                details = json.loads(reply.read(65536))
                if (reply.status != 200 or details.get("serverVersion") != VERSION
                        or details.get("orchestrationProtocolVersion") != 2
                        or details.get("environmentId") != (DATA / "environment-id").read_text().strip()):
                    raise SetupError("Порт 3774 обслуживает другой профиль или несовместимая версия T3.")
                return
            finally:
                client.close()
        except (OSError, http.client.HTTPException, ValueError):
            time.sleep(0.5)
    raise SetupError("T3 не запустился за 90 секунд. Проверьте systemctl status tochi-t3.")


def query(statement, *values):
    # T3 exposes project add but no project list in this release. Only read
    # the projection. All changes go through T3 CLI or orchestration RPC.
    db = sqlite3.connect((DATA / "statev2.sqlite").as_uri() + "?mode=ro", uri=True)
    try:
        return db.execute(statement, values).fetchone()
    finally:
        db.close()


def ensure_project():
    sql = ("SELECT project_id, archived_at FROM projection_projects "
           "WHERE workspace_root=? AND deleted_at IS NULL")
    row = query(sql, str(WORKSPACE))
    if row is None:
        run([T3, "project", "add", "--title", "Tochi", str(WORKSPACE)])
        row = query(sql, str(WORKSPACE))
    if not row or row[1]:
        raise SetupError("Не найден активный проект для ~/tochi-workspace.")
    return row[0]


def dispatch(payload):
    # A five-minute capability stays in memory and travels over a pipe, never argv.
    token = run([T3, "auth", "session", "issue", "--scope", "orchestration:read",
                 "--scope", "orchestration:operate", "--ttl", "5m",
                 "--label", "Tochi setup", "--token-only"])
    if not token or any(c.isspace() for c in token):
        raise SetupError("T3 не выдал локальную сессию.")
    run([NODE, RUNTIME / "rotation_rpc.mjs", "orchestration.dispatchCommand"],
        stdin=json.dumps({"token": token, "payload": payload}))


def current_thread(project):
    config = RUNTIME / "config.json"
    if config.exists():
        tid = json.loads(config.read_text()).get("master_thread")
        if tid:
            return tid, True  # Rotation may have published a successor.
    # Stable even if we crash after dispatch and before the installer writes config.json.
    return "thread:" + str(uuid5(NAMESPACE_URL, f"tochi/{project}/master")), False


def thread_info(project, thread):
    row = query("SELECT project_id, payload_json, deleted_at, archived_at "
                "FROM orchestration_v2_projection_threads WHERE thread_id=?", thread)
    if not row:
        return None
    if row[0] != project or row[2] or row[3]:
        raise SetupError("Мастер-тред закрыт или принадлежит другому проекту.")
    return json.loads(row[1])["modelSelection"]


def bootstrap(provider, model):
    wait_for_server()
    project = ensure_project()
    thread, configured = current_thread(project)
    current = thread_info(project, thread)
    selection = {"instanceId": provider, "model": model, "options": []}
    if current is None:
        if configured:
            raise SetupError("Тред из config.json не найден в T3. Проверьте выбранный профиль.")
        dispatch({
            "type": "thread.create", "threadId": thread, "commandId": thread + ":create",
            "projectId": project, "title": "Tochi", "modelSelection": selection,
            "runtimeMode": "approval-required", "interactionMode": "default", "branch": None,
            "worktreePath": None, "createdBy": "system", "creationSource": "server",
        })
    elif (current["instanceId"], current["model"]) != (provider, model):
        listing = json.loads(run([T3, "thread", "list", "--project", project, "--json"]))
        master = next((t for t in listing if t.get("threadId") == thread), {})
        if master.get("status") != "idle":
            raise SetupError("Для смены модели дождитесь завершения текущего хода T3.")
        dispatch({
            "type": "thread.model-selection.set" if current["instanceId"] == provider else "provider.switch",
            "threadId": thread, "commandId": f"tochi:selection:{uuid4()}", "modelSelection": selection,
        })
    actual = thread_info(project, thread)
    if not actual or (actual["instanceId"], actual["model"]) != (provider, model):
        raise SetupError("T3 не сохранил выбранную модель. Повторите настройку.")
    # Exercise the same read-only WebSocket subscription as the Telegram bridge.
    visible = json.loads(run([NODE, RUNTIME / "t3-status.mjs", thread], timeout=40))
    if not any(t.get("id") == thread for t in visible):
        raise SetupError("Мастер-тред недоступен через локальный WebSocket T3.")
    return {"master_thread": thread, "project_id": project,
            "master_model_selection": actual}


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--provider", choices=["codex", "claude", "claudeAgent"], required=True)
    parser.add_argument("--model", required=True)
    args = parser.parse_args()
    if not args.model.strip() or any(c.isspace() for c in args.model):
        parser.error("Укажите идентификатор модели без пробелов.")
    if os.geteuid() == 0:
        raise SetupError("Запускайте bootstrap.py от пользователя tochi.")
    private = RUNTIME / ".private"
    for directory in (WORKSPACE, RUNTIME, private):
        directory.mkdir(mode=0o700, exist_ok=True)
        if directory.is_symlink() or directory.stat().st_uid != os.geteuid():
            raise SetupError("Ожидается обычный каталог владельца службы T3.")
    # Same advisory lock used by the bridge and rotation. Re-read config under it.
    with (private / "master-route.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        provider = "claudeAgent" if args.provider == "claude" else args.provider
        print(json.dumps(bootstrap(provider, args.model)))


if __name__ == "__main__":
    try:
        main()
    except SetupError as error:
        sys.exit(str(error))
    except BlockingIOError:
        sys.exit("Мастер-тред занят. Дождитесь окончания текущей операции.")
    except (OSError, subprocess.SubprocessError, ValueError, TypeError, KeyError, sqlite3.Error):
        sys.exit("Не удалось проверить T3. Проверьте владельца каталогов, версию и службу tochi-t3.")
