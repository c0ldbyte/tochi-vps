#!/usr/bin/env python3
"""Список «ждёт ответа»: кто написал владельцу и не получил ответа. Просмотр, закрытие и откладывание.

  reply_actions.py list
  reply_actions.py done <reply_id>
  reply_actions.py snooze <reply_id> --until 3h|tomorrow    # tomorrow = завтра 09:00 по местному времени

Отдельной базы нет: список собирается из состояния наблюдателей в .private (reply_watch, wa_watch, mail_watch),
а действия меняют там же поле pending. Запись идёт под тем же flock, что у наблюдателей (state_lock.transaction).
reply_id включает поколение ожидания (first, since): после нового сообщения старый id перестаёт действовать.
"""
import argparse
import fcntl
import hashlib
import json
import os
import sys
import tempfile
import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from rotation_common import local_zone

PRIVATE = Path(__file__).resolve().parent / '.private'
LOCAL_TZ = local_zone()
MAX_AGE = 3 * 24 * 3600  # старше трёх суток «ждёт ответа» уже не новость
LOCK_WAIT = 30
FILES = {'telegram': 'reply-watch-state.json', 'whatsapp': 'wa-watch-state.json'}


class ReplyError(Exception):
    pass


def load(name, private=None):
    try:
        return json.loads(((private or PRIVATE) / name).read_text())
    except (OSError, ValueError):
        return {}


def identity(source, key, pending):
    return hashlib.sha256(json.dumps([source, key, pending.get('first'), pending.get('since')],
                                     sort_keys=True).encode()).hexdigest()


def entries(private=None):
    """(источник, ключ, ожидание, запись с именем собеседника)."""
    for key, state in load(FILES['telegram'], private).items():
        if isinstance(state, dict) and state.get('pending'):
            yield 'telegram', key, state['pending'], state
    for key, pending in (load(FILES['whatsapp'], private).get('pending') or {}).items():
        yield 'whatsapp', key, pending, pending
    mail = load('mail-watch-state.json', private)
    for box, state in mail.items():
        if box in FILES or not isinstance(state, dict) or not isinstance(state.get('pending'), dict):
            continue
        for key, pending in state['pending'].items():
            if isinstance(pending, dict):
                yield box, key, pending, pending


def _since(value):
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except ValueError:
        return None


def replies(now=None, private=None):
    """Текстов переписки здесь нет: только кто, канал, когда и тема письма."""
    now = now or time.time()
    items = []
    for source, key, pending, state in entries(private):
        since = _since(pending.get('since'))
        if not since or now - since > MAX_AGE or pending.get('snoozed_until', 0) > now:
            continue
        about = None
        if source == 'telegram':
            who, channel = str(state.get('who') or key)[:60], source
        elif source == 'whatsapp':
            number = key.split('@')[0]
            who, channel = ('+' + number if key.endswith('@s.whatsapp.net') else f'контакт …{number[-4:]}'), source
        else:
            item = pending.get('item') or {}
            who, channel = str(item.get('name') or item.get('addr') or 'письмо')[:60], 'mail'
            about = str(item.get('subject') or '')[:120] or None
        items.append({'reply_id': identity(source, key, pending), 'channel': channel, 'who': who, 'since': since,
                      'about': about})
    items.sort(key=lambda item: -item['since'])
    return {'items': items}


@contextmanager
def locked(path, wait=LOCK_WAIT):
    with path.with_suffix('.lock').open('a') as lock:
        deadline = time.monotonic() + wait
        while True:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise ReplyError('Наблюдатель обновляет список. Повтори чуть позже') from None
                time.sleep(0.2)
        yield


def save(path, data):
    fd, temp = tempfile.mkstemp(dir=path.parent)  # mkstemp создаёт файл с правами 0600
    try:
        with os.fdopen(fd, 'w') as file:
            json.dump(data, file, ensure_ascii=False, indent=1)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def snooze_until(until, now):
    if until == '3h':
        return now + 3 * 3600
    if until == 'tomorrow':
        tomorrow = datetime.fromtimestamp(now, LOCAL_TZ) + timedelta(days=1)
        return tomorrow.replace(hour=9, minute=0, second=0, microsecond=0).timestamp()
    raise ReplyError('Выбери срок: --until 3h или --until tomorrow')


def act(reply_id, action, until=None, now=None, private=None, wait=LOCK_WAIT):
    now = now or time.time()
    if action not in ('snooze', 'done'):
        raise ReplyError('Неизвестное действие')
    match = next((entry for entry in entries(private) if identity(*entry[:3]) == reply_id), None)
    if not match:
        raise ReplyError('Ожидание уже изменилось. Сначала list')
    source, key = match[:2]
    deadline = snooze_until(until, now) if action == 'snooze' else None
    path = (private or PRIVATE) / FILES.get(source, 'mail-watch-state.json')
    with locked(path, wait):
        data = json.loads(path.read_text())
        if source == 'telegram':
            parent, field = data.get(key, {}), 'pending'
        elif source == 'whatsapp':
            parent, field = data.get('pending', {}), key
        else:
            parent, field = data.get(source, {}).get('pending', {}), key
        current = parent.get(field)
        if not current or identity(source, key, current) != reply_id:
            raise ReplyError('Пришло новое сообщение. Обнови список')
        if deadline:
            current['snoozed_until'] = deadline
        else:
            parent.pop(field)
        save(path, data)
    return {'ok': True}


def main(argv=None):
    parser = argparse.ArgumentParser(description='Список «ждёт ответа» из состояния наблюдателей')
    parser.add_argument('action', choices=['list', 'done', 'snooze'])
    parser.add_argument('reply_id', nargs='?')
    parser.add_argument('--until', choices=['3h', 'tomorrow'])
    args = parser.parse_args(argv)
    try:
        if args.action == 'list':
            result = replies()
        elif not args.reply_id:
            raise ReplyError('Нужен reply_id из list')
        else:
            result = act(args.reply_id, args.action, args.until)
    except ReplyError as error:
        print(json.dumps({'ok': False, 'error': str(error)}, ensure_ascii=False))
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == '__main__':
    sys.exit(main())
