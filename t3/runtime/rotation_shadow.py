"""Read-only master rotation policy, shared by the live and shadow jobs."""
import json
import sqlite3
import time

from rotation_common import (
    CONFIG, PENDING_INPUTS, PRIVATE, TERMINAL, awaits_dispatch, canonical_selection, pending_inputs, projection, read_json,
    schedule_count, thread_info, timestamp,
)

FAILOVER = PRIVATE / 'model-failover.json'
AGE = 12 * 3600
CONTEXT_TOKEN_LIMIT = 250_000
TURN_COUNT_LIMIT = 60
MISMATCH_LIMIT = 2 * 3600
QUEUE_LIMIT = GRACE = 5 * 60
STALL = 15 * 60
WORK_ITEMS = ('assistant_message', 'command_execution', 'dynamic_tool', 'mcp_tool_call',
              'file_change', 'web_search', 'subagent')


def failover_selection(path=None):
    """Учитываем только явно указанную запасную модель при активном переключении."""
    try:
        state = read_json(path or FAILOVER, {}) or {}
    except (OSError, ValueError):
        return None
    if not isinstance(state, dict) or state.get('active') is not True:
        return None
    selection = state.get('fallback')
    if not isinstance(selection, dict) or not selection.get('instanceId') or not selection.get('model'):
        return None
    return selection


def selection_allowed(pinned, actual, path=None):
    """Модель треда совпадает с закреплённой или (при активном failover) с запасной: ротации это не мешает."""
    if pinned is None or canonical_selection(pinned) == canonical_selection(actual):
        return True
    fallback = failover_selection(path)
    if fallback is None:
        return False
    return canonical_selection(fallback) == canonical_selection(actual)


def runs(db, thread):
    return db.execute(
        "SELECT run_id,status,requested_at,completed_at,payload_json "
        "FROM orchestration_v2_projection_runs WHERE thread_id=?", (thread,)).fetchall()


def activity(db, thread, active):
    """Progress needs output, a completed tool, or a settled run, independent of provider reconnects."""
    placeholders = ','.join('?' for _ in WORK_ITEMS)
    rows = db.execute(
        f"SELECT run_id,type,status,updated_at FROM orchestration_v2_projection_turn_items WHERE thread_id=? "
        f"AND type IN ({placeholders}) AND (type='assistant_message' OR status='completed')",
        (thread, *WORK_ITEMS))
    progress, tools = {}, 0
    for row in rows:
        stamp = timestamp(row['updated_at'])
        run_id = row['run_id']
        progress[run_id] = max(progress.get(run_id, 0), stamp)
        if row['type'] != 'assistant_message' and run_id in active:
            tools += 1
    return progress, tools


def context_metrics(db, thread):
    """Возвращает (last_input_tokens, turn_count) из orchestration_v2_projection_provider_turns."""
    try:
        count_row = db.execute(
            'SELECT count(*) FROM orchestration_v2_projection_provider_turns WHERE thread_id=?',
            (thread,),
        ).fetchone()
        turn_count = int(count_row[0]) if count_row and count_row[0] is not None else 0
        tok_row = db.execute(
            "SELECT json_extract(payload_json, '$.turnTokenUsage.inputTokens') "
            "FROM orchestration_v2_projection_provider_turns "
            "WHERE thread_id=? AND json_extract(payload_json, '$.turnTokenUsage.inputTokens') IS NOT NULL "
            "ORDER BY ordinal DESC LIMIT 1",
            (thread,),
        ).fetchone()
        raw_tokens = tok_row[0] if tok_row else 0
        last_input_tokens = int(raw_tokens) if isinstance(raw_tokens, (int, float)) else 0
        return last_input_tokens, turn_count
    except sqlite3.OperationalError:
        return 0, 0


def decide(created, now, oldest, latest, active, force=False, *, last_input_tokens=0, turn_count=0, has_pending=False):
    """The grace window is fixed to the thread's 12-hour boundary; context/turn thresholds wait until idle."""
    if force:
        return 'rotate', 'forced'
    boundary = created + AGE
    if now >= boundary:
        if now < boundary + GRACE and any(
            progress and progress >= boundary - GRACE for _, progress in active
        ):
            return 'defer', '12h grace for a progressing run'
        return 'rotate', '12h'
    if any(now - max(start, progress) >= STALL for start, progress in active):
        return 'rotate', 'active run without progress for 15m'
    if oldest is not None and now - max(oldest, latest) >= QUEUE_LIMIT:
        return 'rotate', 'queue waiting without progress for 5m'
    reasons = []
    if last_input_tokens > CONTEXT_TOKEN_LIMIT:
        reasons.append(f'context tokens > {CONTEXT_TOKEN_LIMIT} ({last_input_tokens})')
    if turn_count >= TURN_COUNT_LIMIT:
        reasons.append(f'turns >= {TURN_COUNT_LIMIT} ({turn_count})')
    if reasons:
        if active or oldest is not None or has_pending:
            return 'defer', 'context threshold reached; waiting for active run or pending input'
        return 'rotate', '; '.join(reasons)
    return 'skip', 'thresholds not reached'


def evaluate_master(old, force=False, *, config_path=CONFIG, pending_path=PENDING_INPUTS, failover_path=None,
                    use_pinned=False):
    config = read_json(config_path)
    if config['master_thread'] != old:
        raise RuntimeError('master route changed')
    pending = pending_inputs(pending_path)
    now = time.time()
    with projection() as db:
        info = thread_info(db, old)
        if info is None:
            raise RuntimeError('current master not in active projection')
        rows = runs(db, old)
        active = {r['run_id']: r for r in rows if r['status'] not in TERMINAL | {'queued'}}
        progress, tools = activity(db, old, active)
        provider = db.execute(
            'SELECT p.status,p.updated_at FROM orchestration_v2_projection_threads t '
            'JOIN orchestration_v2_projection_provider_threads p '
            'ON p.provider_thread_id=t.active_provider_thread_id WHERE t.thread_id=?', (old,)).fetchone()
        scheduled = schedule_count(db, [old])
        last_input_tokens, turn_count = context_metrics(db, old)
    latest = max([*progress.values(), *(timestamp(r['completed_at']) for r in rows
                 if r['status'] == 'completed' and r['completed_at'])], default=0)
    queued = [timestamp(r['requested_at']) for r in rows if r['status'] == 'queued']
    queued.extend(float(v['received']) for v in pending.values()
                  if v.get('target_thread') in (old, None) and awaits_dispatch(v)
                  and isinstance(v.get('received'), (float, int)))
    has_pending = any(
        v.get('target_thread') in (old, None) and (awaits_dispatch(v) or v.get('stage') == 'receipt_unknown')
        for v in pending.values()
    )
    timings = [(timestamp(json.loads(r['payload_json']).get('startedAt') or r['requested_at']),
                progress.get(run_id, 0)) for run_id, r in active.items()]
    created = timestamp(info['created_at'])
    oldest = min(queued, default=None)
    decision, reason = decide(
        created, now, oldest, latest, timings, force,
        last_input_tokens=last_input_tokens, turn_count=turn_count, has_pending=has_pending,
    )
    pinned = config.get('master_model_selection')
    # Пока мастер на запасной модели (failover), закреплённая модель в config.json остаётся основной, а тред намеренно
    # на другой: это не расхождение, и ротация (12 ч и аварийная) не откладывается. Преемник берёт запасную модель.
    failover = failover_selection(failover_path) is not None
    mismatch = not selection_allowed(pinned, info['selection'], failover_path)
    recover_pinned = False
    if use_pinned and pinned is not None and canonical_selection(pinned) != canonical_selection(info['selection']):
        decision, reason = 'rotate', 'forced (recover pinned model)'
        recover_pinned = True
    elif mismatch:
        if pinned is not None and now - created >= AGE + MISMATCH_LIMIT:
            decision, reason = 'rotate', '12h (recover pinned model after mismatch)'
            recover_pinned = True
        else:
            decision, reason = 'defer', 'actual modelSelection differs from pinned configuration'
    result = {'decision': decision, 'reason': reason, 'master': old, 'age_seconds': int(now - created),
              'queued': len(queued), 'oldest_queue_seconds': int(now - oldest) if oldest else None,
              'active': len(active), 'last_progress_seconds': int(now - latest) if latest else None,
              'active_tools_completed': tools, 'provider': dict(provider) if provider else None,
              'scheduled_tasks': scheduled, 'last_input_tokens': last_input_tokens, 'turn_count': turn_count,
              'model_selection': info['selection'],
              'pinned_model_selection': pinned, 'model_mismatch': mismatch, 'failover_active': failover,
              'recover_pinned': recover_pinned}
    return result, info
