#!/usr/bin/env python3
"""Итог дня по неотвеченным сообщениям бота.
Нет открытых пунктов или seen_tracking выключен - молчит. Одно rich-сообщение владельцу со ссылками;
Telegram отверг rich - то же текстом с entities. Повтор в тот же день тем же составом не дублируется."""
import hashlib
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import seen  # noqa: E402
import tglib  # noqa: E402
from rotation_common import local_zone

LOCAL_TZ = local_zone()


def send_digest(items, now=None):
    from flow_store import KEY, SOURCE
    now = now or datetime.now(LOCAL_TZ)
    markdown, text, entities = seen.digest_message(items, int(tglib.TOKEN.split(":", 1)[0]), LOCAL_TZ)
    SOURCE.set({"origin": "seen_digest", "single_task": False})
    # Ключ = день + состав: повтор запуска с теми же пунктами не дублирует итог, другой состав - новый итог.
    ids = ",".join(str(item["message_id"]) for item in items)
    KEY.set("seen-digest-" + now.strftime("%Y%m%d") + "-" + hashlib.sha1(ids.encode()).hexdigest()[:10])
    legacy = [{"method": "sendMessage", "data": {"chat_id": tglib.OWNER_ID, "text": text, "entities": entities,
                                                 "link_preview_options": {"is_disabled": True}}}]
    if tglib.CONFIG.get("rich_replies"):
        part = {"method": "sendRichMessage", "data": {"chat_id": tglib.OWNER_ID, "rich_message": {"markdown": markdown},
                                                      "_fallback": legacy}}
    else:
        part = legacy[0]
    tglib.deliver_part(part["method"], part["data"])


def main():
    if not tglib.CONFIG.get("seen_tracking"):
        return 0
    try:
        items = seen.open_items()
        if not items:
            return 0
        send_digest(items)
        print(f"digest sent: {len(items)} open")
        return 0
    except Exception as error:  # итог не должен падать молча, но и не должен ломать остальное
        print(f"seen_digest failed: {type(error).__name__}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    sys.exit(main())
