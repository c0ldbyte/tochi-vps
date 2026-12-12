"""Явная отправка виджета владельцу через beta API; без фоновых повторов."""
import json
import zlib
from pathlib import Path

import tglib
from delivery import Outbox

BETA_API = f"https://api.telegram.org/beta/bot{tglib.TOKEN}/"
MANUAL_DELAY = 100 * 365 * 24 * 3600


def hold_for_review(box, key, error):
    with box.connect() as db:
        db.execute("UPDATE deliveries SET status='manual_review',lease_until=0,last_error=? WHERE run_id=?",
                   (type(error).__name__, key))


def widget_data(path, caption, thread=None):
    if not caption.strip() or len(caption) > 1024:
        raise ValueError("Нужна подпись до 1024 символов для старых клиентов")
    with Path(path).open('rb') as source:
        raw = source.read(32769)
    if len(raw) > 32768 or b'\0' in raw:
        raise ValueError("HTML должен быть до 32768 байт, без NUL")
    html = raw.decode('utf-8')
    if len(zlib.compress(raw, 9)) > 4096:
        raise ValueError("HTML превышает 4096 байт после zlib")
    data = {'chat_id': tglib.OWNER_ID, 'html': html, 'caption': caption}
    if tglib.thread_id(thread):
        data['message_thread_id'] = tglib.thread_id(thread)
    return data


def send_widget(path, caption, run_id, *, enabled=False, box=None, thread=None):
    if not enabled:
        raise ValueError("Beta-отправка требует явного --enable-beta")
    if not run_id.strip() or len(run_id) > 200:
        raise ValueError("Нужен стабильный run-id до 200 символов")
    data = widget_data(path, caption, thread)
    box = box or Outbox()
    key = 'widget:' + run_id
    if box.is_sent(key):
        return {'status': 'already_sent', 'runId': key}
    # Общий журнал runId, но отправляет только явная команда. Фоновый notifier
    # не должен повторять sendWidget после неизвестного результата сети.
    box.enqueue({'runId': key, 'deliveries': [{'method': 'sendWidget', 'data': data}]}, delay=MANUAL_DELAY)
    row = box.claim(key)
    if row is None:
        raise ValueError("Этот run-id уже отправляется; повтор не выполнен")
    if row['attempts'] > 1:
        hold_for_review(box, key, RuntimeError('reconcile_before_resend'))
        raise ValueError("Результат предыдущей попытки нужно сверить вручную; повтор не выполнен")
    try:
        saved = json.loads(row['payload'])['deliveries'][0]['data']
        response = tglib._request('sendWidget', saved, api_base=BETA_API)
        if not response.get('ok'):
            raise tglib.TelegramError(f"sendWidget: {response.get('error_code')} {response.get('description')}")
        result = response['result']
        if not result.get('widget'):
            raise tglib.TelegramError('sendWidget: в ответе нет Widget, требуется сверка')
        box.advance(key, 1)
        box.sent(key)
        return {'status': 'sent', 'runId': key, 'messageId': result['message_id'],
                'widgetFields': sorted(result['widget']), 'caption': result.get('caption')}
    except Exception as error:
        hold_for_review(box, key, error)
        raise
