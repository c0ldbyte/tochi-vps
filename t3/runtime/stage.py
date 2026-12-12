"""Канал «этап работы» для статус-плашки «⏳ работаю…» в личке.

Мастер или воркер пишет короткий этап командой `tg-stage "читаю код"`, мост подставляет его в плашку.
Состояние - один маленький JSON на тред мастера: .private/stage/<thread>.json, запись атомарная (tmp + rename).
Этап старше STAGE_TTL или записанный до начала текущего запроса мост игнорирует и берёт прежний шаг из T3.
Только стандартная библиотека."""
import json
import os
import re
import time
from pathlib import Path

STAGE_DIR = Path(__file__).resolve().parent / ".private" / "stage"
STAGE_LIMIT = 100
STAGE_TTL = 15 * 60
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
_SECRET = re.compile(r"(?i)(bot\d{6,}:[\w-]{20,}|\b\d{6,}:[\w-]{30,}\b|\b(?:sk|ghp|gho|xox[bap])[-_][\w-]{16,})")


def clean(text):
    """Одна строка без управляющих символов и секретов, не длиннее STAGE_LIMIT."""
    line = _SECRET.sub("***", _CONTROL.sub(" ", str(text or ""))).replace("*", "").replace("`", "").strip(" #>-")
    line = " ".join(line.split())
    return line[:STAGE_LIMIT - 1] + "…" if len(line) > STAGE_LIMIT else line


def _path(thread, directory=None):
    name = re.sub(r"[^A-Za-z0-9._:-]", "_", str(thread))[:120]
    return Path(directory or STAGE_DIR) / f"{name}.json"


def write_stage(thread, text, *, sender=None, directory=None, now=None):
    """Пишет этап для треда мастера. Пустой текст стирает этап. Возвращает записанную строку."""
    path = _path(thread, directory)
    line = clean(text)
    if not line:
        path.unlink(missing_ok=True)
        return ""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps({"text": line, "ts": time.time() if now is None else now, "sender": sender or None},
                              ensure_ascii=False))
    tmp.replace(path)
    return line


def read_stage(thread, *, since=0.0, ttl=STAGE_TTL, directory=None, now=None):
    """Актуальный этап (строка) или None: нет файла, битый JSON, старше ttl или записан раньше since."""
    try:
        data = json.loads(_path(thread, directory).read_text())
        line, ts = clean(data["text"]), float(data["ts"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    current = time.time() if now is None else now
    if not line or ts < since or current - ts > ttl:
        return None
    return line
