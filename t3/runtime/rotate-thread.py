#!/usr/bin/env python3
"""Recover the master route while leaving the outgoing thread and its workers intact."""
import argparse
import json
import os
import sqlite3
import subprocess
import time
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from delivery import Outbox
from master_queue import queued_messages
from rotation_shadow import evaluate_master, runs, selection_allowed
from memory_context import ROTATION_REQUEST
from rotation_common import (
    CONFIG, CONFIG_LOCK, PENDING_INPUTS, PRIVATE, ROOT, ROUTE_LOCK, TERMINAL, canonical_selection, command_status, dispatch, ensure_thread, lock,
    current_run, local_zone, message_run, migrate_schedules, pending_inputs, projection, read_json, schedule_runs, schedules, send_message, thread_info,
    verify_schedules, write_json,
)

PENDING = PENDING_INPUTS
ATTEMPT = PRIVATE / 'rotation-attempt.json'
MEMORY = ROOT / 'tochi-memory'
APP_DB = Path.home() / '.local/share/tochi-app/app.sqlite'
LOCAL_ZONE = local_zone()
RETRY = 60
BOOT_TIMEOUT = 5 * 60


def log(event, **fields):
    print(json.dumps({'rotation': event, **fields}, ensure_ascii=False), flush=True)


def evaluate(old, force=False, use_pinned=False):
    return evaluate_master(old, force, config_path=CONFIG, pending_path=PENDING, use_pinned=use_pinned)


def memory(*args, content=None):
    proc = subprocess.run([str(MEMORY), *args], input=content, capture_output=True, text=True,
                          timeout=330 if args[0] == 'dump' else 45)
    if proc.returncode:
        raise RuntimeError(f'memory {args[0]} failed')
    return proc.stdout.strip()


def handoff_md_path(handoff):
    return Path(handoff).with_suffix('.md')


def write_handoff_md(handoff, summary, probe_token=None):
    import handoff_digest
    return handoff_digest.write_markdown(handoff_md_path(handoff), summary, probe_token=probe_token)


def fresh_summary(old, inherited, probe_token=None):
    """Сводка из журнала ходов и Linear (handoff_digest); None при любой ошибке, ротацию это не останавливает."""
    try:
        import handoff_digest
        return handoff_digest.combine(handoff_digest.build(old, probe_token=probe_token), inherited)
    except Exception as error:
        log('digest failed', reason=f'{type(error).__name__}: {error}'[:200])
        return None


def prepare_handoff(old, attempt, path):
    file = Path(attempt['handoff'])
    if not attempt.get('handoff_ready'):
        token = attempt.setdefault('probe_token', uuid4().hex[:8])
        inherited = memory('latest-summary', old) or memory('latest-summary') or ''
        summary = (fresh_summary(old, inherited, probe_token=token) or inherited
                   or '(Сохранённой сводки нет. См. историю и открытые задачи.)')
        memory('dump', old)
        # Persist the summary with this generation, without involving the old provider.
        if not memory('latest-summary', attempt['new']):
            memory('summary', attempt['new'], '-', content=summary)
        md_file = write_handoff_md(file, summary, probe_token=token)
        write_json(file, {'old': old, 'summary': summary, 'inherited': inherited, 'md': str(md_file),
                          'probe_token': token, 'memory': str(MEMORY)})
        attempt['handoff_md'] = str(md_file)
        attempt['handoff_ready'] = True
        write_json(path, attempt)
    return file


def refresh_summary(old, handoff):
    """Пересобирает сводку на каждом проходе до переключения: между подготовкой и публикацией проходят минуты."""
    try:
        data = read_json(Path(handoff))
        inherited = data.get('inherited', data.get('summary', ''))
        token = data.get('probe_token')
        summary = fresh_summary(old, inherited, probe_token=token)
        md_file = handoff_md_path(handoff)
        if summary and (summary != data.get('summary') or not md_file.exists()):
            write_handoff_md(handoff, summary, probe_token=token)
            write_json(Path(handoff), {**data, 'summary': summary, 'inherited': inherited, 'md': str(md_file)})
    except Exception as error:
        log('digest refresh failed', reason=f'{type(error).__name__}: {error}'[:200])


def sync_selection(attempt, info, path):
    """Модель источника сменилась с начала ротации: это допустимо, когда failover перевёл мастера на запасную модель или вернул
    на основную (selection_allowed). Преемник получает ту же модель, что у источника; состояние failover не трогаем.
    При recover_pinned преемник намеренно создаётся на закреплённой модели из config.json, не копируя модель старого треда."""
    if attempt.get('recover_pinned'):
        pinned = read_json(CONFIG).get('master_model_selection')
        if pinned is None or canonical_selection(pinned) != canonical_selection(attempt['selection']):
            raise RuntimeError('pinned modelSelection changed since rotation began')
        return
    if canonical_selection(info['selection']) == canonical_selection(attempt['selection']):
        return
    if not selection_allowed(read_json(CONFIG).get('master_model_selection'), info['selection']):
        raise RuntimeError('source selection changed since rotation began')
    # The next step will create a missing successor. An existing one can already
    # have the new selection after a retry with a lost command receipt.
    with projection() as db:
        successor = thread_info(db, attempt['new'])
    if successor and canonical_selection(successor['selection']) != canonical_selection(info['selection']):
        same_provider = successor['selection']['instanceId'] == info['selection']['instanceId']
        kind = 'thread.model-selection.set' if same_provider else 'provider.switch'
        dispatch(kind, attempt['new'], f"{attempt['new']}:selection:{uuid4()}", modelSelection=info['selection'])
    if attempt.get('booted') or 'probe_at' in attempt:
        attempt['probe'] = attempt.get('probe', 0) + 1
        attempt.pop('booted', None)
        attempt.pop('probe_at', None)
    log('selection synced', successor=attempt['new'], model=info['selection'].get('model'))
    attempt['selection'] = info['selection']
    write_json(path, attempt)


def verify_provider(attempt, path, handoff):
    thread = attempt['new']
    if attempt.get('booted'):
        return
    check = f"{thread}:probe:{attempt.get('probe', 0)}"
    token = attempt.get('probe_token')
    expected = f'[[ack:{token}]]' if token else '[[ack]]'
    md_candidate = Path(attempt.get('handoff_md') or handoff_md_path(handoff))
    read_target = md_candidate if md_candidate.exists() else Path(handoff)
    with projection() as db:
        run = message_run(db, thread, check)
        rejected = run is None and command_status(db, thread, check, 'message.dispatch') == 'rejected'
        answer = None
        if run and run['status'] == 'completed':
            answer = db.execute(
                "SELECT json_extract(payload_json,'$.text') FROM orchestration_v2_projection_messages "
                "WHERE thread_id=? AND run_id=? AND role='assistant' ORDER BY created_at DESC LIMIT 1",
                (thread, run['run_id'])).fetchone()
    if answer and answer[0] and answer[0].strip() == expected:
        attempt['booted'] = True
        write_json(path, attempt)
        return
    if run is not None:
        if run['status'] in TERMINAL:
            attempt['probe'] = attempt.get('probe', 0) + 1
            write_json(path, attempt)
        elif time.time() - attempt.get('probe_at', time.time()) >= BOOT_TIMEOUT:
            if run['status'] == 'queued':
                dispatch('queued-run.cancel', thread, check + ':timeout', runId=run['run_id'])
            else:
                dispatch('run.interrupt', thread, check + ':timeout', runId=run['run_id'],
                         reason='rotation readiness check timed out')
            raise RuntimeError('successor provider probe timed out; retries use the same thread')
        raise RuntimeError(f"successor probe {run['status']}; awaiting confirmation")
    if rejected:
        attempt['probe'] = attempt.get('probe', 0) + 1
        write_json(path, attempt)
        raise RuntimeError('successor provider probe rejected; retry will use the same thread')
    if token:
        confirm_line = (
            "Найди на первой строке сводки маркер [handoff:<код>] и ответь ровно [[ack:<код>]] "
            "(подставь <код> из файла, без лишнего текста)."
        )
    else:
        confirm_line = f"Если сводка читается, ответь ровно {expected}."
    prompt = (
        f"{ROTATION_REQUEST}\nПрочитай {read_target} и {ROOT / 'tochi-role.md'}. "
        f"Ты преемник мастера {attempt['old']}. Позже мост будет направлять сюда новые входы. "
        f"Перед первым пользовательским ответом перечитай {read_target}: файл обновляется перед переключением "
        f"(полная сверка входов — в {handoff}). "
        f"{confirm_line} "
        "Это проверочный ход. Не перепривязывай задачи, не вызывай tg-send и не меняй конфигурацию."
    )
    attempt['probe_at'] = time.time()
    write_json(path, attempt)
    send_message(thread, check, prompt, model=attempt['selection'])
    raise RuntimeError('successor probe submitted; awaiting confirmation')


def delivery_state(db, thread, pending, box):
    """Use actual run statuses and keep uncertain transport and app receipts in the handoff."""
    outgoing = {row['run_id']: row for row in runs(db, thread)}
    refs = []
    replacements = box.replacement_runs()
    sent = box.sent_run_ids()
    for key, item in pending.items():
        run = current_run(item.get('run_id'), replacements)
        target = item.get('target_thread')
        if item.get('stage') in ('delivered', 'reconciled') or run in sent:
            continue
        if target == thread or run in outgoing or (not target and not run):
            row = outgoing.get(run)
            refs.append({'input': key, 'runId': run, 'stage': item.get('stage'),
                         'status': row['status'] if row else None})
    known = {ref['runId'] for ref in refs}
    for run, row in outgoing.items():
        if run not in known and row['status'] not in TERMINAL:
            refs.append({'runId': run, 'status': row['status']})
    return outgoing, refs


def cancel_queued(old, run, row, attempt, box, *, allow_dispatch):
    key = f"{attempt['new']}:cancel:{run}"
    if allow_dispatch and row['status'] == 'queued':
        with projection() as db:
            attachment = db.execute("SELECT 1 FROM orchestration_v2_projection_messages "
                                    "WHERE thread_id=? AND run_id=? AND role='user' "
                                    "AND json_array_length(payload_json,'$.attachments')>0", (old, run)).fetchone()
        if attachment:
            return None, None
    if allow_dispatch and row['status'] == 'queued' and box.reserve_cancellation(run):
        try:
            dispatch('queued-run.cancel', old, key, runId=run)
        except (RuntimeError, subprocess.SubprocessError):
            # A run could have started between projection and dispatch or the receipt may be lost.
            pass
    with projection() as db:
        receipt = command_status(db, old, key, 'queued-run.cancel')
        current = db.execute('SELECT status,payload_json FROM orchestration_v2_projection_runs WHERE run_id=? '
                             'AND thread_id=?', (run, old)).fetchone()
        if (receipt == 'accepted' and current and current['status'] == 'cancelled'
                and not json.loads(current['payload_json']).get('startedAt')):
            message = db.execute("SELECT payload_json FROM orchestration_v2_projection_messages "
                                 "WHERE thread_id=? AND run_id=? AND role='user'", (old, run)).fetchone()
            box.confirm_cancellation(run)
            return True, json.loads(message[0]) if message else {}
    if receipt == 'rejected' or (current and current['status'] != 'queued'):
        box.release_cancellation(run)
        return False, None
    return None, None


def transferable(item, row):
    msg, prompt = item.get('input'), item.get('prompt') or ''
    return (msg and not msg.get('guest_query_id') and prompt.startswith('[Telegram · ')
            and '[кнопка:' not in prompt and '[tochi-input:' not in prompt
            and not json.loads(row['payload_json']).get('startedAt'))


def resolve_cancellations(old, attempt, path, box, outgoing, *, allow_dispatch=False):
    replays = attempt.setdefault('replays', {})
    intents = attempt.get('cancel_intents', {})
    for run, intent in list(intents.items()):
        row = outgoing.get(run)
        if row is None:
            continue
        cancelled, message = cancel_queued(old, run, row, attempt, box, allow_dispatch=allow_dispatch)
        if cancelled is None:
            # Keep reading receipts, but make no further cancellations in this pass.
            allow_dispatch = False
            continue
        if cancelled:
            if message.get('text'):
                intent['prompt'] = message['text']
            if message.get('attachments'):
                intent['attachments'] = message['attachments']
            replays[run] = intent
        del intents[run]
        write_json(path, attempt)


def reconcile(old, attempt, path, box, *, reload_notifier=None):
    pending = pending_inputs(PENDING)
    with projection() as db:
        outgoing, refs = delivery_state(db, old, pending, box)
        messages = {row['run_id']: row for row in queued_messages(db, old)}
        # Open attempts from the earlier rotator can have sent a cancellation
        # notice before their replay was recorded.
        recovered = {run for run, row in outgoing.items()
                     if row['status'] == 'cancelled'
                     and not json.loads(row['payload_json']).get('startedAt')
                     and command_status(db, old, f"{attempt['new']}:cancel:{run}", 'queued-run.cancel') == 'accepted'}
    replays = attempt.setdefault('replays', {})
    intents = attempt.setdefault('cancel_intents', {})
    replacements = box.replacement_runs()
    recovered.difference_update(replacements)
    unresolved = {current_run(item['queue_edit']['runId'], replacements)
                  for item in pending.values() if item.get('queue_edit') and item['stage'] != 'accepted'}
    candidates = {}
    for ref in refs:
        key, run = ref.get('input'), ref.get('runId')
        if (key is not None and run not in unresolved
                and ref['status'] == 'queued' and ref['stage'] == 'accepted'
                and transferable(pending[key], outgoing[run])
                and not (run in messages and messages[run]['attachments'])):
            candidates.setdefault(run, key)

    for key, item in pending.items():
        run = current_run(item.get('run_id'), replacements)
        if run in recovered and transferable(item, outgoing[run]):
            candidates.setdefault(run, key)
            if not any(ref.get('input') == key for ref in refs):
                refs.append({'input': key, 'runId': run, 'stage': item.get('stage'), 'status': 'cancelled'})

    outstanding = {run for run, row in outgoing.items() if row['status'] == 'queued'}
    planned = {run for run in intents if run not in unresolved
               and not (run in messages and messages[run]['attachments'])}
    all_transferable = outstanding <= (candidates.keys() | planned)
    order = max((plan.get('order', 0) for plan in (*intents.values(), *replays.values())
                 if isinstance(plan, dict)), default=0)
    # Record the full wire text and Telegram route before any cancellation RPC.
    for run in (*sorted(recovered, key=lambda run: outgoing[run]['requested_at']), *messages):
        if run in intents or run in replays or (run not in recovered and not all_transferable):
            continue
        key = candidates.get(run)
        if key is not None:
            item = pending[key]
            prompt = messages[run]['text'] if run in messages else None
            prompt = prompt or box.flow_prompt(run) or item['prompt']
            route = item['input']
        elif run in recovered:
            route = box.route(run)
            with projection() as db:
                row = db.execute("SELECT json_extract(payload_json,'$.text') FROM orchestration_v2_projection_messages "
                                 "WHERE thread_id=? AND run_id=? AND role='user'", (old, run)).fetchone()
            prompt = row[0] if row else None
            if not route or not prompt or not prompt.startswith('[Telegram · '):
                raise RuntimeError('confirmed cancellation lacks durable replay text or route')
            refs.append({'runId': run, 'status': 'cancelled'})
        else:
            continue
        order += 1
        intents[run] = {'input': key, 'prompt': prompt, 'message': route, 'order': order}
    if intents:
        write_json(path, attempt)
    if all_transferable and outstanding and reload_notifier and not attempt.get('notifier_fence_loaded'):
        reload_notifier()
        attempt['notifier_fence_loaded'] = True
        write_json(path, attempt)
    resolve_cancellations(old, attempt, path, box, outgoing, allow_dispatch=all_transferable)

    for ref in refs:
        if ref.get('runId') in replays:
            ref['decision'] = 'confirmed cancelled; replay allowed'
    return refs


def replay(attempt, path, box):
    pending = pending_inputs(PENDING)
    thread = attempt['new']
    def replay_order(entry):
        plan = entry[1]
        return plan.get('order', 0) if isinstance(plan, dict) else 0

    for old_run, plan in sorted(attempt.get('replays', {}).items(), key=replay_order):
        intent = plan if isinstance(plan, dict) else attempt.get('cancel_intents', {}).get(old_run)
        item = None if intent else pending.get(plan)
        if old_run in attempt.get('replay_receipts', {}):
            continue
        if not item and not intent:
            raise RuntimeError(f'original input missing for {old_run}')
        if intent and intent.get('attachments'):
            raise RuntimeError('late native attachments require replay recovery')
        msg_id = f'{thread}:replay:{old_run}'
        with projection() as db:
            run = message_run(db, thread, msg_id)
        if run is None:
            prompt = (intent['prompt'] if intent else
                      attempt.get('replay_prompts', {}).get(old_run) or box.flow_prompt(old_run) or item['prompt'])
            send_message(thread, msg_id, prompt)
            with projection() as db:
                run = message_run(db, thread, msg_id)
        if run is None:
            raise RuntimeError(f'replay receipt unknown for {old_run}')
        route = intent['message'] if intent else item['input']
        box.register_replay(old_run, run['run_id'], route, target=thread, message_id=msg_id)
        attempt.setdefault('replay_receipts', {})[old_run] = run['run_id']
        write_json(path, attempt)


def other_receipts(old):
    refs = {}
    if APP_DB.exists():
        with projection(APP_DB) as db:
            refs['app_inputs'] = [dict(row) for row in db.execute(
                "SELECT id,thread_id,run_id,status FROM messages WHERE agent='tochi' AND role='user' "
                "AND status IN ('sending','sent') AND (thread_id=? OR thread_id IS NULL)", (old,))]
            refs['app_approvals'] = [row[0] for row in db.execute(
                "SELECT id FROM approvals WHERE expires>? AND decided_at IS NULL", (time.time(),))]
    actions = PRIVATE / 'actions.sqlite'
    if actions.exists():
        with projection(actions) as db:
            refs['telegram_approvals'] = [row[0] for row in db.execute(
                "SELECT msg_id FROM actions WHERE kind!='copy' AND expires>? AND used_at IS NULL", (time.time(),))]
    return refs


def archive_signature(thread):
    with projection() as db:
        return db.execute(
            'SELECT max(updated_at) FROM orchestration_v2_projection_messages WHERE thread_id=?',
            (thread,)).fetchone()[0]


def refresh_retired_archive():
    archive_file = PRIVATE / 'rotation-archives.json'
    archives = read_json(archive_file, {})
    if not archives:
        return
    for thread, previous in archives.items():
        newest = archive_signature(thread)
        if newest != previous:
            memory('dump', thread)
            archives[thread] = newest
            write_json(archive_file, archives)
            log('retired archive refreshed', thread=thread)
            return


def restart_notifier():
    # A systemd path unit consumes this marker. The runtime needs no sudo privileges.
    (PRIVATE / 'notify-restart').touch(mode=0o600)


def finish_publication(attempt):
    handoff = Path(attempt['handoff'])
    write_json(handoff, {**read_json(handoff), 'replay_receipts': attempt.get('replay_receipts', {})})
    old = attempt['old']
    newest = archive_signature(old)
    memory('dump', old)
    archive_file = PRIVATE / 'rotation-archives.json'
    write_json(archive_file, {**read_json(archive_file, {}), old: newest})
    restart_notifier()
    memory('retire', attempt['old'])
    ATTEMPT.unlink()


def ensure_queue_drained(thread):
    with projection() as db:
        queued = db.execute("SELECT 1 FROM orchestration_v2_projection_runs "
                            "WHERE thread_id=? AND status='queued' LIMIT 1", (thread,)).fetchone()
    if queued:
        raise RuntimeError('source still has queued turns; master route unchanged')


def rotate(old, dry_run=False, force=False, use_pinned=False):
    attempt = read_json(ATTEMPT, {})
    if not dry_run and attempt.get('cancel_intents') and attempt.get('old') == old:
        try:
            with projection() as db:
                outgoing = {row['run_id']: row for row in runs(db, old)}
            resolve_cancellations(old, attempt, ATTEMPT, Outbox(), outgoing)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
            log('cancellation recovery failed', reason=str(error))
            return 1
    report, info = evaluate(old, force, use_pinned=use_pinned) if use_pinned else evaluate(old, force)
    if 'new' in attempt and old in (attempt.get('old'), attempt['new']):
        report.update(phase=attempt.get('phase', 'legacy'), successor=attempt['new'])
    log('evaluation', **report)
    if dry_run or (report['model_mismatch'] and not report.get('recover_pinned') and not attempt.get('recover_pinned')):
        return 0
    if time.time() < attempt.get('retry_after', 0) and old in (attempt.get('old'), attempt.get('new')):
        return 0
    if attempt.get('new') == old and attempt.get('phase') == 'publishing':
        sources = [attempt['old']]
        migrate_schedules(attempt, ATTEMPT, sources)
        with lock(ROUTE_LOCK, nonblocking=True):
            tasks = schedules()
            verify_schedules(tasks, sources, old, attempt['tasks'])
            handoff = Path(attempt['handoff'])
            write_json(handoff, {**read_json(handoff), 'schedule_runs': schedule_runs(tasks, attempt['tasks'])})
            replay(attempt, ATTEMPT, Outbox())
        finish_publication(attempt)
        log('published', master=old)
        return 0
    if attempt and old not in (attempt.get('old'), attempt.get('new')):
        log('defer', reason='route changed outside unfinished rotation', successor=attempt.get('new'))
        return 1
    if attempt.get('old') != old:
        if report['decision'] != 'rotate':
            try:
                refresh_retired_archive()
            except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
                log('retired archive refresh failed', reason=str(error))
            return 0
        new = 'rotation:' + str(uuid4())
        recover_pinned = bool(report.get('recover_pinned'))
        target_selection = report['pinned_model_selection'] if recover_pinned else info['selection']
        attempt = {'old': old, 'new': new, 'selection': target_selection, 'tasks': {},
                   'phase': 'prepare', 'handoff': str(PRIVATE / 'handoff' / (new + '.json')),
                   **({'recover_pinned': True} if recover_pinned else {})}
        write_json(ATTEMPT, attempt)
    elif report['decision'] == 'defer' and not attempt.get('booted'):
        return 0
    if not attempt.get('handoff'):
        raise RuntimeError('legacy attempt must be reconciled before continuing')
    now = datetime.now(LOCAL_ZONE)
    try:
        sync_selection(attempt, info, ATTEMPT)
        ensure_thread(attempt, info, f"Точи · Telegram · {now:%d.%m %H:%M}")
        handoff = prepare_handoff(old, attempt, ATTEMPT)
        verify_provider(attempt, ATTEMPT, handoff)
        refresh_summary(old, handoff)
        attempt['phase'] = 'schedules'
        write_json(ATTEMPT, attempt)
        migrate_schedules(attempt, ATTEMPT, [old])
        with lock(ROUTE_LOCK, nonblocking=True), lock(CONFIG_LOCK):
            cfg = read_json(CONFIG)
            if cfg['master_thread'] != old:
                raise RuntimeError('master route changed before publication')
            pinned = cfg.get('master_model_selection')
            if not selection_allowed(pinned, attempt['selection']):
                raise RuntimeError('pinned modelSelection changed before publication')
            with projection() as db:
                keys = (attempt['new'],) if attempt.get('recover_pinned') else (old, attempt['new'])
                if any(canonical_selection(thread_info(db, key)['selection']) != canonical_selection(attempt['selection'])
                       for key in keys):
                    raise RuntimeError('modelSelection changed before publication')
            tasks = schedules()
            verify_schedules(tasks, [old], attempt['new'], attempt['tasks'])
            completed_runs = schedule_runs(tasks, attempt['tasks'])
            box = Outbox()
            handoff_data = read_json(handoff)
            external_refs = other_receipts(old)
            refs = reconcile(old, attempt, ATTEMPT, box, reload_notifier=restart_notifier)
            write_json(handoff, {**handoff_data, 'inputs': refs, 'schedule_runs': completed_runs, **external_refs})
            attempt['phase'] = 'publishing'
            write_json(ATTEMPT, attempt)
            if read_json(CONFIG) != cfg:
                raise RuntimeError('config changed during reconciliation; retry publication')
            ensure_queue_drained(old)
            if any(isinstance(plan, dict) and plan.get('attachments') for plan in attempt['replays'].values()):
                raise RuntimeError('late native attachments require replay recovery')
            cfg['master_thread'] = attempt['new']
            write_json(CONFIG, cfg)
            replay(attempt, ATTEMPT, box)
        finish_publication(attempt)
        log('published', master=cfg['master_thread'], schedules=len(attempt['tasks']), inputs=len(refs))
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error, subprocess.SubprocessError) as error:
        attempt['retry_after'] = time.time() + RETRY
        write_json(ATTEMPT, attempt)
        log('retry', phase=attempt['phase'], reason=str(error), retry_after=attempt['retry_after'])
        return 1


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--force', action='store_true')
    parser.add_argument('--use-pinned', action='store_true')
    args = parser.parse_args()
    old = read_json(CONFIG)['master_thread']
    if args.dry_run:
        return rotate(old, dry_run=True, force=args.force, use_pinned=args.use_pinned)
    if old == os.environ.get('TOCHI_ROTATION_PROTECTED_THREAD'):
        log('protected', master=old)
        return 0
    try:
        with lock(PRIVATE / 'rotation.lock', nonblocking=True):
            if read_json(CONFIG)['master_thread'] != old:
                return 0
            return rotate(old, force=args.force, use_pinned=args.use_pinned)
    except BlockingIOError:
        log('defer', reason='rotation lock busy')
        return 0


if __name__ == '__main__':
    raise SystemExit(main())
