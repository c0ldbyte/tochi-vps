"""Отметки «просмотрено» и итог дня.

Мост помнит сообщения бота владельцу в личку, на которые нужен его ответ: вопрос, выбор, подтверждение,
оплата. Закрыть пункт можно реакцией, реплаем, нажатием кнопки под ним или маркером мастера
[[seen: last]] / [[seen: all]] / [[seen: 123, 456]]. При запуске seen_digest.py присылает один итог
по незакрытым (нет открытых - молчит). Хранилище: .private/seen.sqlite. Флаг seen_tracking в config.json."""
import hashlib
import re
import sqlite3
import time
from contextlib import closing, contextmanager
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / ".private/seen.sqlite"
DIGEST_PREFIX = "Итог дня"
EXPIRE_DAYS = 3
MARK_CACHE_SECONDS = 600
SEEN_MARKER = re.compile(r"^[ \t]*\[\[\s*seen\s*(?::\s*([^\]\n]*?))?\s*\]\][ \t]*\n?", re.I | re.M)
KEYWORDS = re.compile(r"\b(оплатить|оплати|подтвердить|подтверди|ответь|выбери|согласуй|нужно от тебя|нужно твоё|нужно твое"
                      r"|жду твой|жду от тебя|нужно решение)\b", re.I)
SKIP_PREFIXES = ("⏳", DIGEST_PREFIX, "Полный ответ для", "✓", "👍")


@contextmanager
def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(DB_PATH, timeout=10)) as db, db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE IF NOT EXISTS items (message_id INTEGER PRIMARY KEY, chat_id INTEGER NOT NULL,
                sent_at REAL NOT NULL, title TEXT NOT NULL, kind TEXT NOT NULL, closed_at REAL, closed_by TEXT);
            CREATE TABLE IF NOT EXISTS marks (key TEXT PRIMARY KEY, ids TEXT NOT NULL, ts REAL NOT NULL);
        """)
        yield db


def plain(markdown):
    """Текст без разметки Markdown для заголовка и поиска."""
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", markdown or "")
    return re.sub(r"[*_`~|>#]+", "", text).strip()


def classify(text, markup=None):
    """Вид пункта: choice / confirm / question / keyword, либо None - ответа не требуется."""
    for row in (markup or {}).get("inline_keyboard") or []:
        for button in row:
            data = button.get("callback_data") or ""
            if data.startswith("k:"):
                return "confirm"
            if data.startswith("c:"):
                return "choice"
    clean = plain(text)
    if not clean or clean.startswith(SKIP_PREFIXES):
        return None
    lines = [line.strip() for line in clean.splitlines() if line.strip()]
    if lines and "?" in lines[-1]:
        return "question"
    if KEYWORDS.search(clean[-400:]):
        return "keyword"
    return None


def title_of(text):
    lines = [line.strip() for line in plain(text).splitlines() if line.strip()]
    line = next((l for l in reversed(lines) if "?" in l), lines[0] if lines else "(без текста)")
    line = re.sub(r"\s+", " ", line)
    return line[:77] + "…" if len(line) > 80 else line


def track(method, data, result, owner_id, now=None):
    """Вызывается после успешной отправки/правки. Записывает пункт, если это личка владельца и нужен ответ."""
    if method not in ("sendMessage", "sendRichMessage", "editMessageText") or not isinstance(result, dict):
        return
    if data.get("chat_id") != owner_id or (result.get("chat") or {}).get("id", owner_id) != owner_id:
        return
    message_id = result.get("message_id")
    text = data.get("text") or (data.get("rich_message") or {}).get("markdown") or ""
    kind = classify(text, data.get("reply_markup")) if message_id else None
    if not kind:
        return
    now = now or time.time()
    with connect() as db:
        db.execute("INSERT INTO items(message_id,chat_id,sent_at,title,kind) VALUES(?,?,?,?,?) "
                   "ON CONFLICT(message_id) DO UPDATE SET title=excluded.title, kind=excluded.kind WHERE closed_at IS NULL",
                   (message_id, owner_id, now, title_of(text), kind))


def close(message_id, how, now=None):
    with connect() as db:
        cur = db.execute("UPDATE items SET closed_at=?, closed_by=? WHERE message_id=? AND closed_at IS NULL",
                         (now or time.time(), how, message_id))
        return cur.rowcount


def close_all(how, now=None):
    with connect() as db:
        return db.execute("UPDATE items SET closed_at=?, closed_by=? WHERE closed_at IS NULL",
                          (now or time.time(), how)).rowcount


def close_last(how, now=None):
    with connect() as db:
        row = db.execute("SELECT message_id FROM items WHERE closed_at IS NULL ORDER BY sent_at DESC, message_id DESC LIMIT 1").fetchone()
    return [row["message_id"]] if row and close(row["message_id"], how, now) else []


def open_items(now=None, expire_days=EXPIRE_DAYS):
    """Незакрытые пункты за последние expire_days; более старые закрываются как expired и в итог не идут."""
    now = now or time.time()
    with connect() as db:
        db.execute("UPDATE items SET closed_at=?, closed_by='expired' WHERE closed_at IS NULL AND sent_at<?",
                   (now, now - expire_days * 86400))
        return [dict(row) for row in db.execute("SELECT * FROM items WHERE closed_at IS NULL ORDER BY sent_at, message_id")]


def strip_markers(text):
    """Вырезает [[seen...]] из ответа мастера. Возвращает (текст, [аргументы маркеров]) ; аргумент '' = last."""
    args = [(m.group(1) or "").strip().lower() or "last" for m in SEEN_MARKER.finditer(text or "")]
    clean = SEEN_MARKER.sub("", text or "").strip() if args else text
    if args and not clean:
        return None, args  # был только маркер: ответ не нужен
    return clean, args


def apply_markers(raw_text, args, now=None):
    """Закрывает пункты по маркерам мастера. Одинаковый ответ в течение 10 минут (повторная сборка плана)
    закрывает те же пункты, а не следующий «последний». Возвращает список закрытых id."""
    if not args:
        return []
    now = now or time.time()
    key = hashlib.sha1(raw_text.encode()).hexdigest()
    with connect() as db:
        db.execute("DELETE FROM marks WHERE ts<?", (now - MARK_CACHE_SECONDS,))
        row = db.execute("SELECT ids FROM marks WHERE key=?", (key,)).fetchone()
    if row:
        return [int(x) for x in row["ids"].split(",") if x]
    ids = []
    for arg in args:
        if arg == "all":
            with connect() as db:
                ids += [r["message_id"] for r in db.execute("SELECT message_id FROM items WHERE closed_at IS NULL")]
            close_all("master", now)
        elif arg == "last":
            ids += close_last("master", now)
        else:
            for number in re.findall(r"\d+", arg):
                if close(int(number), "master", now):
                    ids.append(int(number))
    with connect() as db:
        db.execute("INSERT OR REPLACE INTO marks VALUES(?,?,?)", (key, ",".join(map(str, ids)), now))
    return ids


def _units(text):
    return len(text.encode("utf-16-le")) // 2


def digest_message(items, bot_id, tz):
    """Один итог: (markdown для rich, текст и entities для запасной отправки). Ссылка на каждое сообщение -
    tg://openmessage (личный чат с ботом)."""
    from datetime import datetime
    head = f"{DIGEST_PREFIX}: не ответил на {len(items)}"
    foot = "Закрыть пункт: реакцией на сообщение, ответом или кнопкой под ним."
    md, text, entities = [f"**{head}**", ""], [head, ""], [{"type": "bold", "offset": 0, "length": _units(head)}]
    offset = _units(head) + 2
    for number, item in enumerate(items, 1):
        when = datetime.fromtimestamp(item["sent_at"], tz).strftime("%d.%m %H:%M")
        title = item["title"].replace("[", "(").replace("]", ")")
        url = f"tg://openmessage?user_id={bot_id}&message_id={item['message_id']}"
        prefix, tail = f"{number}. ", f" — {when}"
        md.append(f"{prefix}[{title}]({url}){tail}")
        entities.append({"type": "text_link", "offset": offset + _units(prefix), "length": _units(title), "url": url})
        line = prefix + title + tail
        text.append(line)
        offset += _units(line) + 1
    md += ["", f">{foot}"]
    text += ["", foot]
    return "\n".join(md), "\n".join(text), entities
