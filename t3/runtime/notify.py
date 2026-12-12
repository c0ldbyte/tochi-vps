#!/usr/bin/env python3
"""Доставка финалов T3 по событиям; не запускает и не опрашивает агентов."""
import hashlib
import json
import re
import signal
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import actions
import bridge
import master_queue
import tglib
from delivery import Outbox
from rotation_common import master_route, projection, run_timing, tg_send_message_ids, tg_send_stamps, told_by_command

ROOT = Path(__file__).resolve().parent
NOTIFICATIONS = ROOT / 'notifications.json'
RETIRED_MASTERS = ROOT / '.private/rotation-archives.json'
_NOTIF_CACHE = {'path': None, 'sig': None, 'data': None}


def load_notifications(path=None):
    """Читает notifications.json с кэшированием по (mtime_ns, size)."""
    target = Path(path or NOTIFICATIONS)
    stat = target.stat()
    sig = (stat.st_mtime_ns, stat.st_size)
    if _NOTIF_CACHE['path'] == str(target) and _NOTIF_CACHE['sig'] == sig and _NOTIF_CACHE['data'] is not None:
        return _NOTIF_CACHE['data']
    data = json.loads(target.read_text())
    _NOTIF_CACHE.update(path=str(target), sig=sig, data=data)
    return data


def completion_route(box, origin):
    msg = box.route(origin)
    if not msg:
        return None
    if msg.get('guest_query_id'):
        return msg if msg.get('guest_inline_message_id') else None
    if msg['chat']['type'] == 'private' and msg['chat']['id'] == tglib.OWNER_ID:
        return msg
    return None


ROTATION_INPUT = re.compile(r'ротаци|проверочный ход|Служебный шаг', re.I)
ACK_MARKER_RE = re.compile(r'^\[\[ack(?::[a-z0-9_-]+)?\]\]$', re.I)


def is_ack_marker(text):
    return bool(ACK_MARKER_RE.fullmatch((text or '').strip()))
ALREADY_SENT_WINDOW = 1800
# Пометка «это уже отправлено»: слово об отправке и номер сообщения в той же строке. Просто упомянутый номер
# («нужен ответ по сообщению message_id=42») пометкой не считается.
SENT_WORD = r'(?:отправил\w*|отправлен\w*|уже\s+уш[ёе]л|уже\s+ушл[оаи]|доставлен\w*)'
CITED_MESSAGE = re.compile(SENT_WORD + r'[^\n]{0,80}?message_id\s*=\s*(\d+)', re.I)
ALREADY_SENT = re.compile(CITED_MESSAGE.pattern + r'|уже уш[ёе]л[^\n]{0,40}Telegram', re.I)


def service_final(event, config):
    """Текстовый финал служебного хода мастера: письмо, ответ в чате, итог исполнителя, расписание.

    Доставляем его в личку, когда в этом ходе не было tg-send. Любая неясность оставляет прежнее поведение."""
    since = config.get('service_finals_since')
    if not since or event.get('status') != 'completed' or event.get('parentThreadId') is not None:
        return False
    if event.get('input') in ('telegram', 'user'):
        return False
    if event.get('threadId') != master_route():
        # Прежний мастер после ротации ещё принимает итоги своих исполнителей: их тоже доводим до владельца.
        try:
            retired = json.loads(RETIRED_MASTERS.read_text())
        except (OSError, ValueError):
            retired = {}
        if not event.get('completionOriginRunId') or event.get('threadId') not in retired:
            return False
    if event.get('completedAt', '') < since:
        return False
    text = event.get('text', '').strip()
    if not text or is_ack_marker(text):
        return False
    run, origin = event.get('runId'), event.get('completionOriginRunId') or event.get('runId')
    try:
        rows = None
        for attempt in range(3):
            try:
                with projection() as db:
                    rows = db.execute(
                        "SELECT run_id, type, payload_json FROM orchestration_v2_projection_turn_items "
                        "WHERE run_id IN (?, ?) AND type IN ('user_message', 'command_execution')", (run, origin)).fetchall()
                break
            except sqlite3.OperationalError:
                if attempt == 2:
                    raise
                time.sleep(0.2)
        try:
            stamps = tg_send_stamps(time.time() - 86400)   # квитанции tg-send за сутки
        except (OSError, sqlite3.Error, ValueError) as err:
            print(json.dumps({'service_final': 'stamps_error', 'runId': run, 'errorType': type(err).__name__}),
                  file=sys.stderr, flush=True)
            stamps = None                                  # базы квитанций нет: остаётся код выхода команды
        # «Итог уже ушёл (message_id=…)» во втором ходе по тому же итогу - служебная пометка, а не новость.
        # Верим ей, только если есть квитанции на все названные так сообщения; если номер не назван - если мастер
        # что-то отправлял за последние полчаса. Без базы квитанций пометке не верим: повтор лучше потери.
        if ALREADY_SENT.search(text) and stamps is not None:
            cited = {int(number) for number in CITED_MESSAGE.findall(text)}
            try:
                proven = (cited <= tg_send_message_ids(time.time() - 86400) if cited else
                          any(stamp >= time.time() - ALREADY_SENT_WINDOW for stamp in stamps))
            except (OSError, sqlite3.Error, ValueError) as err:
                print(json.dumps({'service_final': 'receipts_error', 'runId': run, 'errorType': type(err).__name__}),
                      file=sys.stderr, flush=True)
                proven = False
            if proven:
                return False
        for row in rows:
            item = json.loads(row['payload_json'])
            if row['type'] == 'command_execution':
                if row['run_id'] == run and told_by_command(item, stamps):
                    return False  # мастер уже написал владельцу сам
                continue
            head = (item.get('text') or '')[:400]
            if item.get('createdBy') == 'user' or head.startswith(('[Telegram · ', '[Приложение · ')):
                return False  # у ответа есть свой канал
            if ROTATION_INPUT.search(head):
                return False
    except (OSError, sqlite3.Error, ValueError, TypeError) as error:
        print(json.dumps({'service_final': 'error', 'runId': run, 'errorType': type(error).__name__}), file=sys.stderr, flush=True)
        return False
    return True


def accept(event, config, started_at, box=None):
    status = event.get('status')
    routed_worker = (tglib.CONFIG.get('flow_enabled') and event.get('parentThreadId') is not None
                     and event.get('input') == 'telegram')
    if status not in ('completed', 'waiting', 'running', 'failed', 'interrupted', 'cancelled') or (event.get('parentThreadId') is not None and not routed_worker):
        return False
    if status in ('running', 'failed', 'interrupted', 'cancelled'):
        if not routed_worker and not config.get('live_thread_events'):
            return False
        if event.get('input') != 'telegram':
            return False
        if not routed_worker and event.get('threadId') != master_route():
            if status == 'running' or not (box or Outbox()).route(event.get('runId')):
                return False
        if event.get('completedAt', event.get('createdAt', '')) < config['live_since']:
            return False
    if not event.get('runId') or not event.get('text', '').strip():
        return False
    if origin := event.get('completionOriginRunId'):
        since = config.get('delegated_private_since')
        routed = (bool(since) and status == 'completed' and event.get('parentThreadId') is None
                  and event.get('input') == 'system'
                  and event.get('completedAt', '') >= max(since, started_at, config.get('delivery_allowlist_since', ''))
                  and event.get('threadId') not in config.get('exclude_thread_ids', [])
                  and not is_ack_marker(event['text'])
                  and bool(completion_route(box or Outbox(), origin)))
        if not routed and service_final(event, config):
            event['serviceFinal'] = True
            return True
        return routed
    if (is_ack_marker(event['text']) and event.get('input') != 'telegram'
            and not (box or Outbox()).route(event['runId'])):
        return False
    excluded = event.get('threadId') in config.get('exclude_thread_ids', [])
    if config.get('delivery_allowlist'):
        # Разрешающий список: в Telegram идут только ответы на сообщения из Telegram (в том числе
        # из тредов исполнителей) и тред Точи. Список исключений остаётся запасным для остальных.
        from_telegram = event.get('input') == 'telegram'
        # Рестарт заново читает историю с `since`; события старше delivery_allowlist_since не рассылаем
        if event.get('completedAt', event.get('createdAt', '')) < config.get('delivery_allowlist_since', ''):
            return False
        if not (from_telegram or event.get('threadId') == master_route()) or (excluded and not from_telegram):
            return False
    elif excluded:
        return False
    # Мастер-тред: в Telegram только ответы на входы из Telegram. Служебные ходы
    # (приёмка воркеров, события tg-flow) Владелец не получает; нужное мастер шлёт сам.
    if (config.get('master_telegram_only') and event.get('threadId') == master_route()
            and event.get('input') != 'telegram'):
        if service_final(event, config):
            event['serviceFinal'] = True
            return True
        return False
    # Ответы на сообщения, набранные прямо в T3, Владелец уже видит там.
    if event.get('input') in config.get('skip_inputs', []):
        return False
    # Старые прямые ответы мост уже доставлял. Не рассылаем их повторно при установке.
    if event.get('input') == 'telegram' and event.get('status') == 'completed' and event.get('completedAt', '') < started_at:
        return False
    return True


def reconcile_moved_input(box, event):
    if event.get('input') != 'telegram' or event.get('parentThreadId') is not None:
        return False
    run_id = event.get('originRunId', event['runId'])
    move = master_queue.moved_input(event.get('threadId'), run_id)
    if move is None:
        return False
    old_run, new_run, message_id, active_input = move
    if not active_input:
        box.confirm_cancellation(old_run)
        return True
    msg = box.route(old_run)
    if msg:
        box.register_replay(old_run, new_run, msg, target=event['threadId'], message_id=message_id, moved=True)
    if event['runId'] == old_run or event.get('status') == 'running':
        return True
    if not msg:
        raise RuntimeError('moved Telegram route not registered yet')
    event['routeSourceRunId'] = old_run
    return False


def deliver_due(box):
    try:
        return box.dispatch(tglib.deliver_part, notification_plan,
                            should_deliver=lambda event: not reconcile_moved_input(box, event))
    except Exception as error:
        print(json.dumps({'delivery': 'retry', 'errorType': type(error).__name__}), file=sys.stderr, flush=True)
        return False


def fallback_expired(box, config):
    """Потолок повторов: после delivery_fallback_after секунд ошибок финальный ответ уходит
    владельцу обычным сообщением, мастеру пишется заметка. Промежуточные статусы просто закрываются."""
    limit = config.get('delivery_fallback_after')
    if not limit:
        return
    for row in box.expired(limit):
        run_id = row['run_id']
        try:
            event = json.loads(row['payload'])
            if reconcile_moved_input(box, event):
                box.close(run_id, 'dropped')
                continue
            if event.get('completionOriginRunId') or event.get('routeSourceRunId'):
                continue  # Keep the original reply route and outbox cursor.
            if run_id.startswith('progress:') or event.get('status') not in ('completed', 'failed', 'interrupted', 'cancelled'):
                box.close(run_id, 'dropped')
                continue
            if is_ack_marker(event.get('text', '')):
                box.close(run_id, 'dropped')
                continue
            for part in plain_plan(event):
                tglib.deliver_part(part['method'], part['data'])
            box.close(run_id, 'fallback_sent')
            note_master(event, row)
        except Exception as error:
            print(json.dumps({'delivery': 'fallback_failed', 'errorType': type(error).__name__}), file=sys.stderr, flush=True)
            box.postpone(run_id, 120)


def note_master(event, row):
    """Заметка мастеру: ответ не дошёл по маршруту и ушёл обычным сообщением. Ошибка заметки не страшна."""
    text = (f"[служебно, не от владельца] Ответ из треда «{event.get('title', '?')}» ({row['run_id']}) не доставился по "
            f"маршруту, {row['attempts']} попыток ({row['last_error']}); отправлен владельцу обычным сообщением в личку. "
            "Проверь маршрут ответа, если это было сообщение из Telegram.")
    try:
        subprocess.run([tglib.CONFIG.get('t3_bin') or str(Path.home() / '.local/bin/t3'), 'thread', 'send', '--json', master_route(), '-'],
                       input=text, capture_output=True, text=True, timeout=60)
    except Exception as error:
        print(json.dumps({'delivery': 'master_note_failed', 'errorType': type(error).__name__}), file=sys.stderr, flush=True)


def notification_plan(event):
    source = event.get('provenance') or {}
    if tglib.CONFIG.get('flow_enabled') and source.get('single_task'):
        from flow_store import FlowStore
        with FlowStore().connect() as db:
            newer = db.execute("SELECT receipt FROM flow_inputs WHERE target=? AND state='accepted' ORDER BY updated DESC LIMIT 1",
                               (source.get('thread'),)).fetchone()
        if newer and json.loads(newer['receipt'])['runId'] != event.get('originRunId', event.get('runId')):
            event = {**event, 'text': '**Предыдущий шаг: новая поправка ещё обрабатывается.**\n\n' + event['text']}
    if event.get('requestId'):
        proc = subprocess.run([bridge.NODE,
                               str(ROOT / 't3-events.mjs'), '--requests', '--since', '1970-01-01T00:00:00Z',
                               '--thread-id', event['threadId']], capture_output=True, text=True, timeout=45)
        if proc.returncode:
            raise RuntimeError('request freshness unavailable')
        snapshots = [json.loads(line) for line in proc.stdout.splitlines() if line.strip()]
        if not snapshots:
            raise RuntimeError('request snapshot missing')
        current = next((request for row in snapshots for request in row['requests']
                        if request['requestId'] == event['requestId']), None)
        if current is None:
            return []  # Ответ уже дан, старый pending не показываем.
        event = current
    if event.get('serviceFinal'):
        if '[[' in event.get('text', ''):
            event = {**event, 'text': bridge.apply_seen_markers(event['text'])}
        return plain_plan(event, titled=False)
    if origin := event.get('completionOriginRunId'):
        box = Outbox()
        msg = completion_route(box, origin)
        if not msg:
            raise RuntimeError('route unavailable for delegated completion')
        if msg.get('guest_inline_message_id'):
            with box.connect() as db:
                previous = db.execute('SELECT status FROM deliveries WHERE run_id=?', (origin,)).fetchone()
            if not previous or previous['status'] in ('pending', 'sending'):
                raise RuntimeError('waiting for initial guest reply before delegated completion')
        return bridge.delivery_plan(msg, event['text'])
    if '[[' in event.get('text', ''):
        event = {**event, 'text': bridge.apply_seen_markers(event['text'])}  # [[seen: ...]] мастера
    box = Outbox()
    origin = event.get('originRunId', event.get('runId'))
    msg = box.route(origin)
    if event.get('input') == 'telegram' and not msg:
        raise RuntimeError('telegram route not registered yet')
    guest = bool(msg and msg.get('guest_query_id'))  # Guest Mode: в чате бота нет, статусов и реакций не шлём
    if event.get('status') == 'running':
        if guest:
            return []
        with box.connect() as db:
            if db.execute('SELECT 1 FROM deliveries WHERE run_id=?', (origin,)).fetchone():
                return []
        text = event['text'] if msg['chat']['type'] == 'private' else 'Готовлю ответ на твой запрос.'
        plan = [{'method': 'sendMessage', 'data': {'chat_id': msg['chat']['id'],
                 **tglib.message_parts(text[:1500])[0],
                 'reply_parameters': {'message_id': msg['message_id'], 'allow_sending_without_reply': True},
                 'link_preview_options': {'is_disabled': True}, **tglib.topic(msg)}}]
        if msg['chat']['type'] == 'private' and tglib.CONFIG.get('rich_streaming') and bridge.rich_enabled():
            # Стриминг: промежуточный комментарий - временный черновик на 30 с, а не сообщение в чате.
            draft_id = int(hashlib.sha1(origin.encode()).hexdigest()[:8], 16) or 1
            return [{'method': 'sendRichMessageDraft', 'data': {
                'chat_id': msg['chat']['id'], 'draft_id': draft_id, **tglib.topic(msg),
                'rich_message': bridge.rich_content(text[:1500]), '_fallback': plan}}]
        return plan
    if msg and event.get('status') in ('completed', 'failed', 'interrupted', 'cancelled'):
        delivery_plan = bridge.delivery_plan
        progress = None
        if not event.get('routeSourceRunId'):
            with box.connect() as db:
                progress = db.execute("SELECT payload FROM deliveries WHERE run_id=? AND status='sent'",
                                      (f'progress:{origin}',)).fetchone()
        progress_event = json.loads(progress[0]) if progress else {}
        drafted = any(part['method'] == 'sendRichMessageDraft' for part in progress_event.get('deliveries') or [])
        if (msg['chat']['type'] == 'private' and progress_event.get('deliveries') and not drafted
                and len(event['text']) <= 1500 and progress_event['text'].strip() == event['text'].strip()
                and '[[' not in event['text']):
            return []
        if event['text'].strip() == tglib.ACK_MARKER and not guest:
            return [{'method': 'setMessageReaction', 'data': {'chat_id': msg['chat']['id'],
                     'message_id': msg['message_id'], 'reaction': [tglib.CONFIG.get('done_reaction') or {'type': 'emoji', 'emoji': '👍'}]}}]
        status_id = None
        if load_notifications().get('replace_progress_with_final'):
            parts = progress_event.get('deliveries') or []
            receipt = parts[0].get('receipt', {}) if parts else {}
            if receipt.get('chat_id') == msg['chat']['id']:
                status_id = receipt.get('message_id')
        return delivery_plan(msg, event['text'], status_id)
    return plain_plan(event)


def plain_plan(event, titled=True):
    """Обычное сообщение владельцу в личку: поздний итог или запасная доставка после потолка повторов."""
    title = event.get('title', 'Итог задачи').replace('*', '').replace('_', '')
    # Маркеры [[choices]]/[[confirm]] становятся кнопками и в поздних итогах; 🔊 только у ответов моста.
    text, markup = actions.prepare_answer(event['text'], tglib.OWNER_ID, True, tts=False)
    body = f"**{title}**\n\n{text}" if titled else text
    plan = [{'method': 'sendMessage', 'data': {'chat_id': tglib.OWNER_ID, **part,
             'link_preview_options': {'is_disabled': True}}}
            for part in tglib.message_parts(body)]
    if markup:
        plan[-1]['data']['reply_markup'] = markup
    if bridge.rich_enabled() and len(body) <= bridge.RICH_MAX:
        return [bridge.rich_single(tglib.OWNER_ID, body, plan, markup)]
    return plan


def main():
    config = load_notifications()
    if not config.get('enabled'):
        return
    box = Outbox()
    stop = threading.Event()
    wake = threading.Event()
    command = [config.get('node') or bridge.NODE, str(ROOT / 't3-events.mjs'), '--since', config['since']]
    if config.get('live_thread_events'):
        command += ['--live-thread', master_route(), '--live-since', config['live_since']]
    if tglib.CONFIG.get('flow_enabled'):
        command += ['--flow-since', tglib.CONFIG['flow_since'], '--flow-threads-file', str(ROOT / '.private/flow/bound-threads.json')]
    process = subprocess.Popen(command,
                               stdout=subprocess.PIPE, text=True, bufsize=1)

    def terminate(*_):
        stop.set()
        wake.set()
        process.terminate()

    signal.signal(signal.SIGTERM, terminate)
    signal.signal(signal.SIGINT, terminate)

    def sender():
        while not stop.is_set():
            wake.clear()
            if not deliver_due(box):
                fallback_expired(box, config)
                wake.wait(2)

    worker = threading.Thread(target=sender, daemon=True)
    worker.start()
    try:
        for line in process.stdout:
            try:
                event = json.loads(line)
                if tglib.CONFIG.get('flow_enabled'):
                    from flow_runtime import Flow
                    flow = Flow(master_route(), tglib.TOKEN.split(':', 1)[0])
                    with flow.store.connect() as db:
                        saved_source = db.execute('SELECT payload FROM flow_events WHERE identity=?',
                                                 ('run-source:' + event.get('runId', ''),)).fetchone()
                    if saved_source:
                        event['provenance'] = json.loads(saved_source['payload'])
                    if event.get('parentThreadId') is not None and not tglib.CONFIG.get('flow_frozen'):
                        try:
                            flow.completion_event(event)
                        except Exception as error:
                            print('flow_completion_pending:' + type(error).__name__, file=sys.stderr, flush=True)
                current = load_notifications()
                if accept(event, current, current['activatedAt'], box):
                    if event.get('status') == 'completed' and event.get('input') == 'telegram':
                        try:
                            with projection() as db:
                                timings = run_timing(db, event['runId'])
                            if timings is not None:
                                print(json.dumps({'bridge_phase': 't3_execution', 'runId': event['runId'],
                                                  **timings}), flush=True)
                        except (OSError, ValueError, sqlite3.Error) as error:
                            print('t3_execution_timing_unavailable:' + type(error).__name__, flush=True)
                    immediate = event.get('input') == 'telegram' and event.get('status') != 'cancelled'
                    delay = 2 if event.get('status') == 'running' else 0 if immediate else 8
                    box.enqueue(event, delay=delay)
                    wake.set()
            except (ValueError, KeyError):
                print('invalid event ignored', file=sys.stderr, flush=True)
    finally:
        stop.set()
        wake.set()
        process.terminate()
        process.wait(timeout=15)
        worker.join(timeout=35)
    if process.returncode and process.returncode != -signal.SIGTERM:
        raise SystemExit(1)


if __name__ == '__main__':
    main()
