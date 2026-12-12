"""Связь с приложением «Точи»: вопрос, решённый в Telegram, помечается решённым в приложении.
Приложение держит свои вопросы в SQLite ~/.local/share/tochi-app/app.sqlite; мост меняет там одну строку и пишет событие.
Сбой или отсутствие приложения Telegram не мешают: функции возвращают False и не бросают."""
import json
import os
import sqlite3
import time
from contextlib import closing
from pathlib import Path


def app_db():
    return Path(os.environ.get("TOCHI_APP_DATA", Path.home() / ".local/share/tochi-app")) / "app.sqlite"


def decided(ref, yes, path=None):
    """Вопрос приложения `ref` решён кнопкой в Telegram. True, если приложение его закрыло."""
    path = Path(path or app_db())
    if not ref or not path.exists():
        return False
    try:
        with closing(sqlite3.connect(str(path), timeout=10)) as db, db:
            changed = db.execute("UPDATE approvals SET state=?, decided_at=?, decided_by='telegram' "
                                 "WHERE id=? AND state IN ('pending','confirming')",
                                 ("approved" if yes else "rejected", time.time(), ref)).rowcount
            if changed:
                db.execute("INSERT INTO events(kind,payload,created) VALUES('approval',?,?)",
                           (json.dumps({"id": ref}), time.time()))
        return bool(changed)
    except sqlite3.Error:
        return False


def changed(path=None):
    """Wake application readers; actions.sqlite remains authoritative for button decisions."""
    path = Path(path or app_db())
    if not path.exists():
        return
    try:
        with closing(sqlite3.connect(str(path), timeout=10)) as db, db:
            db.execute("INSERT INTO events(kind,payload,created) VALUES('approval','{}',?)", (time.time(),))
    except sqlite3.Error as error:
        import logging
        logging.warning('app decision notification: %s', error)
