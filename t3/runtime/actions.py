"""Кнопки под ответами мастера: маркеры [[choices]] / [[confirm]], кнопка 🔊 и хранилище токенов.

В callback_data лежит только короткий токен, контекст - в .private/actions.sqlite.
Кнопки выбора действуют CHOICE_TTL секунд и один раз; 🔊 - TTS_TTL секунд, можно повторять."""
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent / ".private/actions.sqlite"
CHOICE_TTL = 30 * 60
TTS_TTL = 7 * 24 * 3600
KEEP = 14 * 24 * 3600
MAX_OPTIONS = 4
OPTION_LIMIT = 60
CONFIRM_LIMIT = 1000
TTS_MIN_CHARS = 400
TTS_LABEL = "🔊 Озвучить"
CHOSEN = "x"  # callback_data кнопки-отметки «✓ выбрано»: нажатие ничего не делает

# Маркер - последняя непустая строка ответа целиком. Маркер в середине текста (например,
# в объяснении формата) не срабатывает.
MARKER = re.compile(r"\[\[(choices|confirm)\s*:\s*(.*?)\]\]", re.S | re.I)


WRAPPED = re.compile(r"(?:^|\n)([ \t]*[`*_>]+[ \t]*)(\[\[(?:choices|confirm)\s*:.*?\]\])[`*_.]*$", re.S | re.I)


def _unwrap_last_line(stripped):
    """Маркер последней строкой, обёрнутый в `код`, **жирный** или цитату, тоже маркер: модели так пишут."""
    match = WRAPPED.search(stripped)
    if not match or "\n" in match.group(2):
        return stripped
    return stripped[:match.start(1)] + match.group(2)


def parse_marker(text):
    """Возвращает (текст без маркера, spec или None). spec: {'kind': 'choices', 'options': [...]}
    или {'kind': 'confirm', 'action': '...'}. Некорректный маркер не трогаем."""
    stripped = _unwrap_last_line(text.rstrip())
    start = stripped.rfind("[[")
    if start < 0 or not stripped.endswith("]]") or (start and stripped[start - 1] != "\n"):
        return text, None
    match = MARKER.fullmatch(stripped[start:])
    if not match:
        return text, None
    kind, body = match.group(1).lower(), match.group(2).strip()
    clean = stripped[:start].rstrip()
    if kind == "choices":
        options = [o.strip()[:OPTION_LIMIT] for o in body.split("|") if o.strip()]
        if not options:
            return text, None
        return clean, {"kind": "choices", "options": options[:MAX_OPTIONS]}
    if not body:
        return text, None
    if len(body) > CONFIRM_LIMIT:
        body = body[:CONFIRM_LIMIT - 1].rstrip() + "…"
    return clean, {"kind": "confirm", "action": body}


# Похоже, что ответ предлагает владельцу выбор, а маркера кнопок нет. Грубая эвристика
# для журнала и недельного аудита: на доставку не влияет, ложные срабатывания допустимы.
CHOICE_HINT = re.compile(r"(вариант|выбери|выбирай|что выбираешь|какой (?:из|вариант)|как (?:поступим|лучше)|"
                         r"(?:^|\n)\s*(?:\*\*)?(?:[1-4][.)]|[АБВAB][.)])\s)", re.I)


def offers_choice_without_buttons(text):
    """True, если в конце ответа вопрос с вариантами, а маркера [[choices]] / [[confirm]] нет."""
    tail = (text or "").rstrip()[-900:]
    if "?" not in tail or MARKER.search(tail) or "[[ack]]" in tail:
        return False
    return bool(CHOICE_HINT.search(tail))


def visible_text(clean, spec, private):
    """Текст, который увидит Владелец. Подтверждение всегда показывает действие целиком.
    В группе кнопок нет: варианты остаются строкой текста."""
    if spec and spec["kind"] == "confirm":
        return f"{clean}\n\n**Подтвердить:** {spec['action']}".strip()
    if spec and not private:
        return f"{clean}\n\nВарианты: {' / '.join(spec['options'])}".strip()
    return clean


class Store:
    def __init__(self, path=None):
        self.path = str(path or DB_PATH)
        with self.connect() as db:
            db.execute("""CREATE TABLE IF NOT EXISTS actions (
                token TEXT PRIMARY KEY, kind TEXT NOT NULL, chat_id INTEGER NOT NULL, payload TEXT NOT NULL,
                created REAL NOT NULL, expires REAL NOT NULL, step INTEGER NOT NULL DEFAULT 0, used_at REAL)""")
            # приложение «Точи» делит вопросы с Telegram. msg_id - сообщение с кнопками (чтобы пометить его решённым
            # из приложения), decision - чем закончился вопрос (yes/no).
            have = {row[1] for row in db.execute("PRAGMA table_info(actions)")}
            for column, spec in (("msg_id", "INTEGER"), ("decision", "TEXT")):
                if column not in have:
                    db.execute(f"ALTER TABLE actions ADD COLUMN {column} {spec}")
        os.chmod(self.path, 0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, kind, chat_id, payload, ttl, now=None):
        now = now or time.time()
        token = secrets.token_hex(6)
        with self.connect() as db:
            db.execute("DELETE FROM actions WHERE created<?", (now - KEEP,))
            db.execute("INSERT INTO actions(token,kind,chat_id,payload,created,expires) VALUES(?,?,?,?,?,?)",
                       (token, kind, chat_id, json.dumps(payload, ensure_ascii=False), now, now + ttl))
        return token

    def get(self, token):
        with self.connect() as db:
            row = db.execute("SELECT * FROM actions WHERE token=?", (token,)).fetchone()
        if row is None:
            return None
        row = dict(row)
        row["payload"] = json.loads(row["payload"])
        return row

    def check(self, token, chat_id, now=None):
        """(row, None) если кнопку можно нажать, иначе (row|None, причина: missing|expired|used)."""
        row = self.get(token)
        if row is None or row["chat_id"] != chat_id:
            return row, "missing"
        if row["used_at"] is not None:
            return row, "used"
        if row["expires"] <= (now or time.time()):
            return row, "expired"
        return row, None

    def claim(self, token, chat_id, step=0, now=None, decision=None):
        """Атомарно помечает кнопку использованной. True только для первого нажатия."""
        now = now or time.time()
        with self.connect() as db:
            cur = db.execute("UPDATE actions SET used_at=?, decision=? WHERE token=? AND chat_id=? AND used_at IS NULL "
                             "AND expires>? AND step=?", (now, decision, token, chat_id, now, step))
        return cur.rowcount == 1

    def unclaim(self, token, chat_id):
        """Откатывает claim, если зафиксировать вход для мастера не удалось."""
        with self.connect() as db:
            db.execute("UPDATE actions SET used_at=NULL, decision=NULL WHERE token=? AND chat_id=?", (token, chat_id))

    def bind_source(self, token, source):
        if not source.get('thread') or not source.get('run'):
            return
        with self.connect() as db:
            row = db.execute('SELECT payload FROM actions WHERE token=?', (token,)).fetchone()
            if row:
                payload = json.loads(row[0])
                payload['source'] = {'thread': source['thread'], 'run': source['run']}
                db.execute('UPDATE actions SET payload=? WHERE token=?', (json.dumps(payload, ensure_ascii=False), token))

    def for_source(self, thread, run, spec):
        if not thread or not run or not spec:
            return None
        with self.connect() as db:
            rows = db.execute("SELECT token,payload FROM actions WHERE kind=? ORDER BY created DESC", (spec['kind'],)).fetchall()
        for row in rows:
            payload = json.loads(row['payload'])
            if payload.get('source') == {'thread': thread, 'run': run} and all(payload.get(k) == v for k, v in spec.items() if k != 'kind'):
                return self.get(row['token'])
        return None

    def attach_message(self, token, message_id):
        """Запоминает сообщение с кнопками, чтобы приложение могло пометить его решённым."""
        with self.connect() as db:
            db.execute("UPDATE actions SET msg_id=? WHERE token=? AND msg_id IS NULL", (message_id, token))

    def set_decision(self, token, decision):
        with self.connect() as db:
            db.execute("UPDATE actions SET decision=? WHERE token=?", (decision, token))

    def confirms(self, since, now=None):
        """Вопросы-подтверждения: все не истёкшие и не использованные плюс закрытые/истёкшие после `since`."""
        now = now or time.time()
        with self.connect() as db:
            rows = db.execute("SELECT * FROM actions WHERE kind='confirm' AND (created>? OR (used_at IS NULL AND expires>?)) "
                              "ORDER BY created DESC", (since, now)).fetchall()
        result = []
        for row in rows:
            row = dict(row)
            row["payload"] = json.loads(row["payload"])
            result.append(row)
        return result

    def advance(self, token, chat_id, now=None):
        """Первый шаг подтверждения: step 0 -> 1, срок не продлевается."""
        now = now or time.time()
        with self.connect() as db:
            cur = db.execute("UPDATE actions SET step=1 WHERE token=? AND chat_id=? AND used_at IS NULL "
                             "AND expires>? AND step=0", (token, chat_id, now))
        return cur.rowcount == 1


# --- клавиатуры -------------------------------------------------------------

def choice_rows(token, options):
    return [[{"text": option, "callback_data": f"c:{token}:{i}"}] for i, option in enumerate(options)]


def confirm_rows(token, step=0):
    yes = ("✅ Да", f"k:{token}:y") if step == 0 else ("✅ Точно, да", f"k:{token}:Y")
    return [[{"text": yes[0], "callback_data": yes[1], "style": "success"},
             {"text": "❌ Нет", "callback_data": f"k:{token}:n", "style": "danger"}]]


def tts_rows(token):
    return [[{"text": TTS_LABEL, "callback_data": f"t:{token}"}]]


def chosen_rows(label):
    return [[{"text": f"✓ {label}"[:OPTION_LIMIT + 2], "callback_data": CHOSEN}]]


def replace_rows(markup, token, new_rows):
    """Меняет ряды кнопок с этим токеном на new_rows (пустой список - убрать), остальные оставляет."""
    rows, inserted = [], False
    for row in (markup or {}).get("inline_keyboard", []):
        if any(f":{token}" in (button.get("callback_data") or "") for button in row):
            if not inserted:
                rows.extend(new_rows)
                inserted = True
        else:
            rows.append(row)
    return {"inline_keyboard": rows}


CONFIRM_BUTTON = re.compile(r"^[kc]:([0-9a-f]+):(?:[yYn]|[0-9]+)$")


def confirm_token(markup):
    """Токен подтверждения из клавиатуры сообщения или None."""
    for row in (markup or {}).get("inline_keyboard", []):
        for button in row:
            match = CONFIRM_BUTTON.match(button.get("callback_data") or "")
            if match:
                return match.group(1)
    return None


def remember_sent(method, data, result):
    """Хук tglib.call: после отправки сообщения с кнопками подтверждения записывает его номер в хранилище.
    Любой сбой молча игнорируется: отправка не должна зависеть от приложения."""
    try:
        if method not in ("sendMessage", "sendRichMessage", "editMessageText", "editMessageRich") or not isinstance(result, dict) or not result.get("message_id"):
            return
        token = confirm_token((data or {}).get("reply_markup"))
        if token:
            store = Store()
            store.attach_message(token, result["message_id"])
            from flow_store import SOURCE
            store.bind_source(token, SOURCE.get())
    except Exception:  # noqa: BLE001
        pass


def tts_button_enabled():
    """Озвучка требует явного включения и отдельной установки локальной модели."""
    import tglib
    return tglib.CONFIG.get('tts_button') is True


def prepare_answer(answer, chat_id, private, store=None, tts=True):
    """Ответ мастера -> (видимый текст, reply_markup или None). Кнопки только в личке:
    варианты/подтверждение по маркеру и 🔊 под длинным ответом."""
    clean, spec = parse_marker(answer)
    text = visible_text(clean, spec, private)
    if not private:
        return text, None
    if not spec and offers_choice_without_buttons(answer):
        import sys
        print("buttons: ответ предлагает выбор без маркера [[choices]]",
              file=sys.stderr, flush=True)
    rows = []
    if spec:
        store = store or Store()
        if spec["kind"] == "choices":
            token = store.create("choices", chat_id, {"options": spec["options"]}, CHOICE_TTL)
            rows += choice_rows(token, spec["options"])
        else:
            token = store.create("confirm", chat_id, {"action": spec["action"]}, CHOICE_TTL)
            rows += confirm_rows(token)
    if tts and tts_button_enabled() and len(text) > TTS_MIN_CHARS:
        store = store or Store()
        rows += tts_rows(store.create("tts", chat_id, {"text": text}, TTS_TTL))
    blocks = re.findall(r"^ {0,3}```[^\n]*\n(.*?)^ {0,3}```[ \t]*$", text, re.M | re.S)
    blocks = [block.removesuffix('\n') for block in blocks if block.strip()]
    if blocks:
        store = store or Store()
        token = store.create('copy', chat_id, {'blocks': blocks}, TTS_TTL)
        rows.append([{'text': '📋 Копировать', 'callback_data': f'p:{token}'}])
    return text, ({"inline_keyboard": rows} if rows else None)


def parse_callback(data):
    """'c:tok:2' -> ('c', 'tok', '2'); мусор -> None."""
    parts = (data or "").split(":")
    if len(parts) == 2 and parts[0] in ("t", "p"):
        return parts[0], parts[1], ""
    if len(parts) == 3 and parts[0] in ("c", "k"):
        return tuple(parts)
    return None
