"""Общие функции Bot API для моста и tg-send. Только стандартная библиотека."""
import json
import mimetypes
import os
import re
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path

import formatting

ROOT = Path(__file__).resolve().parent
PRIVATE = ROOT / ".private"
CONFIG = json.loads((ROOT / "config.json").read_text())
TOKEN = (PRIVATE / "token").read_text().strip()
OWNER_ID = int((PRIVATE / "owner_id").read_text().strip())
API = f"https://api.telegram.org/bot{TOKEN}/"
CHATS_FILE = PRIVATE / "chats.json"
# Финал мастера ровно из этого маркера означает "сообщение принято, текст не нужен": только реакция.
ACK_MARKER = "[[ack]]"


if OWNER_ID <= 0 or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", TOKEN):
    raise ValueError("Проверьте token и owner_id в ~/tg-chief/.private")


_BOT_URL_TOKEN_RE = re.compile(r'(?i)(https?://api\.telegram\.org/(?:file/|beta/)?bot)[^/\s\'"<>]+')


def redact_token(value):
    """Удаляет токен бота (как литерал TOKEN, так и из URL Bot API) из текста ошибок и логов."""
    text = str(value)
    if TOKEN:
        text = text.replace(TOKEN, "[REDACTED]")
    return _BOT_URL_TOKEN_RE.sub(r"\1[REDACTED]", text)


class TelegramError(Exception):
    def __init__(self, *args, rejected=False):
        super().__init__(*args)
        self.rejected = rejected


def _raw_request(method, data=None, files=None, timeout=30, api_base=None):
    payload = data or {}
    if ("chat_id" in payload and method != "leaveChat" and payload["chat_id"] not in allowed_chats()):
        raise TelegramError("recipient not allowed", rejected=True)
    if (method == "answerGuestQuery" or "inline_message_id" in payload) and CONFIG.get("allow_guests") is not True:
        raise TelegramError("guest replies disabled", rejected=True)
    if files:
        boundary = uuid.uuid4().hex
        body = b""
        for key, value in (data or {}).items():
            body += f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"\r\n\r\n{value}\r\n'.encode()
        for key, path in files.items():
            path = Path(path)
            mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            safe_name = path.name.replace("\\", "_").replace('"', "'").replace("\r", "").replace("\n", "")
            body += (f'--{boundary}\r\nContent-Disposition: form-data; name="{key}"; filename="{safe_name}"\r\n'
                     f"Content-Type: {mime}\r\n\r\n").encode() + path.read_bytes() + b"\r\n"
        body += f"--{boundary}--\r\n".encode()
        headers = {"Content-Type": f"multipart/form-data; boundary={boundary}"}
    else:
        body = json.dumps(data or {}).encode()
        headers = {"Content-Type": "application/json"}
    req = urllib.request.Request((api_base or API) + method, data=body, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as error:
        try:
            return json.load(error)
        except ValueError:
            raise TelegramError(f"{method}: HTTP {error.code}", rejected=400 <= error.code < 500) from None
    except urllib.error.URLError as error:
        reason = type(error.reason).__name__ if isinstance(error.reason, BaseException) else redact_token(error.reason)
        raise OSError(f"{method}: URLError ({reason})") from None



RECEIPT_METHODS = {'sendMessage', 'editMessageText', 'editMessageCaption', 'editMessageMedia',
                   'sendPhoto', 'sendDocument', 'sendMediaGroup', 'sendVoice', 'sendAudio',
                   'sendVideo', 'sendAnimation', 'sendVideoNote', 'sendSticker', 'sendWidget', 'sendRichMessage'}


def _request(method, data=None, files=None, timeout=30, api_base=None):
    send = lambda: _raw_request(method, data, files, timeout, api_base)
    if method not in RECEIPT_METHODS:
        return send()
    from flow_store import FlowStore, ReceiptUnknown, KEY, SEQUENCE, SOURCE
    # CLI receipts and request IDs remain useful without Linear reply routing.
    if not CONFIG.get('flow_enabled') and 'sender_thread' not in SOURCE.get():
        return send()
    try:
        part = SEQUENCE.get() + 1
        SEQUENCE.set(part)
        key = KEY.get()
        return FlowStore().outgoing(TOKEN.split(':', 1)[0], method, data or {}, files, send,
                                    request_key=(key + ':' + str(part)) if key else None)
    except ReceiptUnknown:
        raise
    except Exception as error:
        raise ReceiptUnknown('Telegram result requires reconciliation: ' + type(error).__name__) from None


def _track_seen(method, data, result):
    """ запоминаем сообщения владельцу, на которые нужен ответ. Сбой не мешает отправке."""
    if not CONFIG.get("seen_tracking") or method not in ("sendMessage", "sendRichMessage", "editMessageText"):
        return
    try:
        import seen
        seen.track(method, data or {}, result, OWNER_ID)
    except Exception as error:
        print(f"warn: seen tracking: {type(error).__name__}: {error}", file=sys.stderr, flush=True)


def topic(msg):
    """Тема личного чата (Bot API 9.3, режим тем у бота): {'message_thread_id': N} из входящего сообщения.
    Пусто, если сообщение вне тем (общий чат) или не из лички: у групп message_thread_id значит другое."""
    msg = msg or {}
    thread = msg.get("message_thread_id")
    if isinstance(thread, int) and thread > 0 and (msg.get("chat") or {}).get("type") == "private":
        return {"message_thread_id": thread}
    return {}


def thread_id(thread):
    """Нормализует номер темы из аргумента (None, 0, строка) в int или None."""
    try:
        value = int(thread)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def _remember_confirm(method, data, result):
    """ номер сообщения с кнопками подтверждения нужен приложению «Точи», чтобы пометить вопрос решённым."""
    try:
        import actions
        actions.remember_sent(method, data, result)
    except Exception:  # noqa: BLE001
        pass


def call(method, data=None, files=None, timeout=30):
    """Вызов Bot API с повтором при 429. Возвращает result или бросает TelegramError.
    Тема не найдена (удалена, режим тем выключили): тот же запрос уходит без message_thread_id в общий чат."""
    for _ in range(5):
        resp = _request(method, data, files, timeout)
        if resp.get("ok"):
            _track_seen(method, data, resp["result"])
            _remember_confirm(method, data, resp["result"])
            return resp["result"]
        if (resp.get("error_code") == 400 and data and data.get("message_thread_id")
                and "thread not found" in str(resp.get("description", "")).lower()):
            print(f"warn: {method}: topic {data['message_thread_id']} not found; sending without topic",
                  file=sys.stderr, flush=True)
            data = {k: v for k, v in data.items() if k != "message_thread_id"}
            continue
        retry = (resp.get("parameters") or {}).get("retry_after")
        if resp.get("error_code") == 429 and retry:
            time.sleep(retry + 1)
            continue
        code = resp.get('error_code')
        raise TelegramError(f"{method}: {code} {resp.get('description')}",
                            rejected=isinstance(code, int) and 400 <= code < 500)
    raise TelegramError(f"{method}: too many retries", rejected=True)


def flow_allowed(operation):
    """tg-flow заморожен флагом flow_frozen; flow_unfrozen в config.json - список операций, которые работают несмотря на заморозку."""
    return not CONFIG.get('flow_frozen') or operation in CONFIG.get('flow_unfrozen', [])


def split_text(text, limit=4000):
    """Режет текст по переносам строк, чтобы части были не длиннее limit."""
    parts = []
    while len(text) > limit:
        cut = text.rfind("\n", 0, limit)
        if cut < limit // 2:
            cut = limit
        parts.append(text[:cut])
        text = text[cut:].lstrip("\n")
    if text:
        parts.append(text)
    return parts or ["(пустой ответ)"]


def message_parts(text, limit=4000, formatted=None):
    enabled = os.environ.get("TG_FORMATTED_MESSAGES", "1") == "1" if formatted is None else formatted
    if enabled:
        text = formatting.thread_links(text, CONFIG.get('thread_web_base_url'))
    return formatting.parts(text, limit, enabled)


GUEST_MORE = "\n\n…полностью - в личке"
CAPTION_LIMIT = 1024


def guest_excerpt(text, limit, formatted=None):
    parts = message_parts(text, limit=limit, formatted=formatted)
    if len(parts) == 1:
        return parts[0], False
    first = message_parts(text, limit=limit - len(GUEST_MORE), formatted=formatted)[0]
    return {**first, 'text': first['text'] + GUEST_MORE}, True


def call_with_entities(method, data, files=None):
    """Если Telegram отверг разметку, доставляем тот же текст без выделений."""
    try:
        return call(method, data, files=files)
    except TelegramError as error:
        if "400" not in str(error) or not any(word in str(error).lower() for word in ("entity", "entities")):
            raise
        plain = _without_entities(method, data)
        if plain is None:
            raise
        print(f"{method}: Telegram rejected formatting; using plain text", file=sys.stderr)
        return call(method, plain, files=files)


def _without_entities(method, data):
    """Тот же запрос без разметки или None, если разметки в нём не было.
    В answerGuestQuery entities лежат внутри result.input_message_content."""
    if method == "answerGuestQuery":
        content = (data.get("result") or {}).get("input_message_content") or {}
        if not content.get("entities"):
            return None
        content = {k: v for k, v in content.items() if k != "entities"}
        return {**data, "result": {**data["result"], "input_message_content": content}}
    if method == "editMessageMedia" and data["media"].get("caption_entities"):
        return {**data, "media": {k: v for k, v in data["media"].items() if k != "caption_entities"}}
    if not (data.get("entities") or data.get("caption_entities")):
        return None
    return {k: v for k, v in data.items() if k not in ("entities", "caption_entities")}


# Правка статуса невозможна, если сообщение удалили или оно устарело: тогда часть уходит новым сообщением.
EDIT_GONE = ("message to edit not found", "message can't be edited", "message_id_invalid")


def deliver_part(method, data):
    """Исполняет часть плана доставки. Служебный ключ _fallback - список частей прежнего
    формата (Markdown -> entities): если Telegram отверг rich-часть (ответ API с ошибкой), уходят они.
    Сетевую ошибку без ответа API не подменяем, чтобы не продублировать уже принятое."""
    fallback = data.get("_fallback")
    if fallback is None:
        return _deliver_part(method, data)
    data = {k: v for k, v in data.items() if k != "_fallback"}
    try:
        return _deliver_part(method, data)
    except TelegramError as error:
        print(f"warn: {method}: {error}; using entities fallback", file=sys.stderr, flush=True)
        result = None
        for part in fallback:
            result = _deliver_part(part["method"], part["data"])
        return result


def _deliver_part(method, data):
    """editMessageText с сообщением-статусом при невозможной правке уходит реплаем
    (ключ reply_to_if_missing - служебный)."""
    if method == "answerGuestQuery":
        return deliver_guest(data)
    if method == "editMessageText" and data.get("inline_message_id") and "rich_message" not in data:
        return deliver_guest_text(data)
    if method != "editMessageText":
        return call_with_entities(method, data)
    data = dict(data)
    reply_to = data.pop("reply_to_if_missing", None)
    try:
        return call_with_entities(method, data)
    except TelegramError as error:
        text = str(error).lower()
        if "message is not modified" in text:
            return None
        if not reply_to or not any(word in text for word in EDIT_GONE):
            raise
        data.pop("message_id")
        data["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        return call_with_entities("sendRichMessage" if "rich_message" in data else "sendMessage", data)


def guest_rejected(error):
    return any(code in str(error) for code in (" 400 ", " 403 "))


def edit_guest(method, data):
    try:
        return call_with_entities(method, data)
    except TelegramError as error:
        if "message is not modified" in str(error).lower():
            return True
        raise


def guest_fallback_notice(method, error, note):
    print(f"warn: {method}: {error}; answer goes to owner", file=sys.stderr, flush=True)
    call("sendMessage", {"chat_id": OWNER_ID, "text": note})


def deliver_guest_text(data):
    data = dict(data)
    owner_copy = data.pop("_guest_owner_copy", False)
    method = "editMessageText"
    try:
        try:
            return edit_guest(method, data)
        except TelegramError as error:
            if not guest_rejected(error) or "no text in the message to edit" not in str(error).lower():
                raise
        # The master may already have attached media through tg-send.
        method = "editMessageCaption"
        text = data["text"]
        if formatting.units(text) > CAPTION_LIMIT:
            # Reserve room for one suffix even if the group excerpt already has it.
            source = text.removesuffix(GUEST_MORE) if owner_copy else text
            part = message_parts(source, limit=CAPTION_LIMIT - len(GUEST_MORE), formatted=False)[0]
            end = formatting.units(part["text"])
            part["text"] += GUEST_MORE
            caption_shortened = True
            part["entities"] = [{**entity, "length": min(entity["length"], end - entity["offset"])}
                                for entity in data.get("entities", []) if entity["offset"] < end]
        else:
            part, caption_shortened = data, False
        result = edit_guest(method, {"inline_message_id": data["inline_message_id"],
                            "caption": part["text"], "caption_entities": part.get("entities", [])})
        if caption_shortened and not owner_copy:
            call_with_entities("sendMessage", {"chat_id": OWNER_ID, "text": text,
                               "entities": data.get("entities", []), "link_preview_options": {"is_disabled": True}})
        return result
    except TelegramError as error:
        if not guest_rejected(error):
            raise
        guest_fallback_notice(method, error, "⚠️ Не удалось обновить сообщение в гостевом чате. Ответ ниже.")
        if not owner_copy:
            return call_with_entities("sendMessage", {"chat_id": OWNER_ID, "text": data["text"],
                                      "entities": data.get("entities", []),
                                      "link_preview_options": {"is_disabled": True}})
        return None


def send_guest_media(inline_id, path, kind, caption="", formatted=None):
    copy = send_photo(OWNER_ID, path) if kind == "photo" else send_file(OWNER_ID, path)
    file_id = copy["photo"][-1]["file_id"] if kind == "photo" else copy["document"]["file_id"]
    part, shortened = guest_excerpt(caption, CAPTION_LIMIT, formatted) if caption else ({"text": ""}, False)
    data = {"inline_message_id": inline_id, "media": {"type": kind, "media": file_id,
            "caption": part["text"], "caption_entities": part.get("entities", [])}}
    try:
        edit_guest("editMessageMedia", data)
    except TelegramError as error:
        if not guest_rejected(error):
            raise
        guest_fallback_notice("editMessageMedia", error, "⚠️ Гостевой чат не принял вложение. Копия файла здесь.")
        if caption:
            send_text(OWNER_ID, caption, formatted=formatted)
        return copy, False
    if shortened:
        send_text(OWNER_ID, caption, formatted=formatted)
    return copy, True


def deliver_guest(data):
    """Ответ на гостевой вызов (Bot API 10.0): одно сообщение в чат, где бота нет.
    Запрос устарел, закрыт или чат не принял ответ (400/403) - текст не теряем, отправляем владельцу в личку."""
    if "rich_message" in ((data.get("result") or {}).get("input_message_content") or {}):
        return call("answerGuestQuery", data)  # отказ уходит выше, на _fallback в прежнем формате
    try:
        return call_with_entities("answerGuestQuery", data)
    except TelegramError as error:
        if not guest_rejected(error):
            raise
        content = (data.get("result") or {}).get("input_message_content") or {}
        guest_fallback_notice("answerGuestQuery", error,
                              "⚠️ Гостевой вызов не принял ответ (устарел или закрыт). Ответ был такой:")
        return call_with_entities("sendMessage", {"chat_id": OWNER_ID, "text": content.get("message_text", ""),
                                                  "entities": content.get("entities", []),
                                                  "link_preview_options": {"is_disabled": True}})


def text_payloads(chat_id, text, reply_to=None, formatted=None, markup=None, thread=None):
    """Тела sendMessage для текста; reply_markup (кнопки) - под последней частью, как в мосте.
    thread - номер темы личного чата (все части идут в неё)."""
    payloads = []
    for i, part in enumerate(message_parts(text, formatted=formatted)):
        data = {"chat_id": chat_id, **part, "link_preview_options": {"is_disabled": True}}
        if thread_id(thread):
            data["message_thread_id"] = thread_id(thread)
        if reply_to and i == 0:
            data["reply_parameters"] = {"message_id": reply_to, "allow_sending_without_reply": True}
        payloads.append(data)
    if markup:
        payloads[-1]["reply_markup"] = markup
    return payloads


def send_text(chat_id, text, reply_to=None, formatted=None, markup=None, thread=None):
    return [call_with_entities("sendMessage", data) for data in text_payloads(chat_id, text, reply_to, formatted, markup, thread)]


def set_reaction(chat_id, message_id, reaction=None):
    """Ставит одну реакцию (ReactionType) на сообщение; None снимает реакции бота."""
    return call("setMessageReaction", {"chat_id": chat_id, "message_id": message_id,
                                       "reaction": [reaction] if reaction else []})


def edit_text(chat_id, message_id, part):
    result = call_with_entities("editMessageText", {"chat_id": chat_id, "message_id": message_id,
                                **part, "link_preview_options": {"is_disabled": True}})
    return result


def delete_message(chat_id, message_id):
    return call("deleteMessage", {"chat_id": chat_id, "message_id": message_id})


def send_photo(chat_id, path, caption="", reply_to=None, formatted=None, thread=None):
    caption_parts = message_parts(caption, limit=1000, formatted=formatted) if caption else []
    data = {"chat_id": chat_id}
    if thread_id(thread):
        data["message_thread_id"] = thread_id(thread)
    if caption_parts:
        first = caption_parts[0]
        data.update(caption=first["text"], caption_entities=json.dumps(first["entities"]))
    if reply_to:
        data["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
    result = call_with_entities("sendPhoto", data, files={"photo": path})
    for part in caption_parts[1:]:
        call_with_entities("sendMessage", {"chat_id": chat_id, **part,
                                          "link_preview_options": {"is_disabled": True},
                                          **({"message_thread_id": thread_id(thread)} if thread_id(thread) else {})})
    return result


def send_file(chat_id, path, caption="", reply_to=None, thread=None):
    data = {"chat_id": chat_id, "caption": caption[:1000]}
    if thread_id(thread):
        data["message_thread_id"] = thread_id(thread)
    if reply_to:
        data["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
    return call("sendDocument", data, files={"document": path}, timeout=300)


def send_voice(chat_id, path, reply_to=None, thread=None):
    """Голосовое OGG/Opus реплаем. Если голосовые запрещены настройками приватности - аудиофайлом."""
    data = {"chat_id": chat_id}
    if thread_id(thread):
        data["message_thread_id"] = thread_id(thread)
    if reply_to:
        data["reply_parameters"] = json.dumps({"message_id": reply_to, "allow_sending_without_reply": True})
    try:
        return call("sendVoice", data, files={"voice": path}, timeout=120)
    except TelegramError as error:
        if "VOICE_MESSAGES_FORBIDDEN" not in str(error):
            raise
        return call("sendAudio", data, files={"audio": path}, timeout=120)


def answer_callback(callback_id, text="", alert=False):
    data = {"callback_query_id": callback_id}
    if text:
        data.update(text=text[:200], show_alert=alert)
    return call("answerCallbackQuery", data)


def answer_ephemeral(callback_id, text):
    """Служебный ответ на кнопку: эфемерное сообщение, видно только нажавшему.
    Флаг ephemeral_replies; при любой ошибке - прежний всплывающий ответ."""
    if text and CONFIG.get('ephemeral_replies'):
        try:
            resp = _raw_request('sendMessage', {'text': text[:4096],
                                                'ephemeral_message_parameters': {'callback_query_id': callback_id}})
            if resp.get('ok'):
                try:
                    answer_callback(callback_id)  # API требует закрыть запрос
                except (TelegramError, OSError):
                    pass
                return
            print(f"warn: ephemeral reply: {resp.get('error_code')} {resp.get('description')}", file=sys.stderr, flush=True)
        except (TelegramError, OSError, ValueError) as error:
            print(f"warn: ephemeral reply: {type(error).__name__}", file=sys.stderr, flush=True)
    return answer_callback(callback_id, text)


def edit_markup(chat_id, message_id, markup):
    return call("editMessageReplyMarkup", {"chat_id": chat_id, "message_id": message_id,
                                           "reply_markup": markup or {"inline_keyboard": []}})


def allowed_chats():
    chats = {OWNER_ID}
    if CONFIG.get("allow_groups") is True and CHATS_FILE.exists():
        chats.update(chat for chat in json.loads(CHATS_FILE.read_text()) if type(chat) is int and chat < 0)
    return chats


def remember_chat(chat_id):
    if CONFIG.get("allow_groups") is not True or type(chat_id) is not int or chat_id >= 0:
        return
    chats = allowed_chats() - {OWNER_ID}
    if chat_id not in chats:
        chats.add(chat_id)
        tmp = CHATS_FILE.with_name(CHATS_FILE.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            json.dump(sorted(chats), stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, CHATS_FILE)


def forwarded_author(msg):
    origin = msg.get("forward_origin") or {}
    user = origin.get("sender_user") or msg.get("forward_from") or {}
    chat = origin.get("chat") or origin.get("sender_chat") or msg.get("forward_from_chat") or {}
    return (" ".join(filter(None, (user.get("first_name"), user.get("last_name"))))
            or origin.get("sender_user_name") or msg.get("forward_sender_name") or chat.get("title")
            or ("?" if origin or msg.get("forward_from") or msg.get("forward_from_chat") else None))
