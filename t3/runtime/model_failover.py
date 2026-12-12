#!/usr/bin/env python3
"""Опциональная замена модели между ходами. Входящие сообщения не переотправляются."""
import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from uuid import uuid4

from rotation_common import (CONFIG, CONFIG_LOCK, PRIVATE, ROOT, ROUTE_LOCK, TERMINAL, canonical_selection,
                             dispatch, lock, projection, read_json, write_json)

STATE = PRIVATE / 'model-failover.json'
LOCK = PRIVATE / 'model-failover.lock'
WINDOW = 10 * 60
ENTER_AFTER = 2
PROBE_EVERY = 10 * 60
PROBE_EVERY_MAX = 30 * 60
PROBE_TIMEOUT = 5 * 60
HOLD_MARGIN = 60
HOLD_MAX = 6 * 3600
PROBES_TO_RETURN = 3
PROBE_PROMPT = ('Проверка доступности. Ответь только словом OK. Не используй инструменты, не читай файлы, '
                'не запускай команды и никому не пиши.')
CAPACITY = ('no capacity available', 'model_capacity_exhausted', 'resource_exhausted', 'usage limit reached',
            'reached your antigravity quota', 'quota exceeded', 'quota exhausted', 'insufficient quota',
            'model is overloaded', 'overloaded_error', 'server overloaded', 'temporarily overloaded',
            'service unavailable', 'rate limit exceeded', 'rate_limit_error', 'too many requests')
CAPACITY_CODES = {'RESOURCE_EXHAUSTED', 'MODEL_CAPACITY_EXHAUSTED', 'UNAVAILABLE', '429', '503'}
_STATUS_CODE = re.compile(r'\b(?:http|status|error|code)[\s:=]*(?:429|503)\b', re.I)
_RESET_IN = re.compile(r'resets?\s+in\s+(\d+(?:\.\d+)?)\s*(second|sec|minute|min|hour|hr|h|m|s)', re.I)


def iso(moment):
    return datetime.fromtimestamp(moment, timezone.utc).strftime('%Y-%m-%dT%H:%M:%S.000Z')


def is_capacity(failure):
    failure = failure if isinstance(failure, dict) else {}
    message = str(failure.get('message') or '')
    lowered = message.lower()
    return (any(sign in lowered for sign in CAPACITY) or failure.get('class') == 'usage_limit'
            or str(failure.get('code') or '').upper() in CAPACITY_CODES or bool(_STATUS_CODE.search(message)))


def _unix(value):
    try:
        return datetime.fromisoformat(str(value).replace('Z', '+00:00')).timestamp()
    except ValueError:
        return None


def reset_time(failure, at=None):
    """Сброс квоты из resetAt или фразы «reset in N minutes» от времени сбоя."""
    failure = failure if isinstance(failure, dict) else {}
    found = _unix(failure['resetAt']) if failure.get('resetAt') else None
    if found:
        return found
    match = _RESET_IN.search(str(failure.get('message') or ''))
    if not match:
        return None
    unit = match.group(2).lower()
    seconds = float(match.group(1)) * (3600 if unit in ('hour', 'hr', 'h') else 60 if unit in ('minute', 'min', 'm') else 1)
    return (time.time() if at is None else at) + seconds


def hold_until(failures, now):
    """Учитываем самый поздний сброс квоты, но не блокируем проверку больше шести часов."""
    resets = [item['reset'] for item in failures if item.get('reset') and item['reset'] > now]
    return min(max(resets) + HOLD_MARGIN, now + HOLD_MAX) if resets else None


def settings(config):
    policy = config.get('model_failover') or {}
    if policy.get('enabled') is not True:
        return None
    master = config.get('master_thread')
    primary, fallback = config.get('master_model_selection'), policy.get('fallback')
    if not isinstance(master, str) or not master.strip():
        raise ValueError('master_thread')
    names = []
    for selection in (primary, fallback):
        if not isinstance(selection, dict):
            raise ValueError('model selection')
        pair = (selection.get('instanceId'), selection.get('model'))
        if not all(isinstance(part, str) and part.strip() for part in pair):
            raise ValueError('instanceId/model')
        if not isinstance(selection.get('options', []), list):
            raise ValueError('options')
        names.append(pair)
    if names[0] == names[1]:
        raise ValueError('same model')
    return master, primary, fallback


def probe_status(db, probe):
    if not probe:
        return None, None, None
    thread = probe['thread']
    if not thread.startswith('failover-probe:'):
        raise ValueError('invalid probe')
    last = db.execute('SELECT run_id, status FROM orchestration_v2_projection_runs WHERE thread_id=? '
                      'ORDER BY ordinal DESC LIMIT 1', (thread,)).fetchone()
    if not last:
        return 'pending', None, None
    run, status = last
    if status not in TERMINAL:
        return 'pending', (run, status), None
    if status == 'completed':
        return 'ok', None, None
    errors = db.execute("SELECT payload_json FROM orchestration_v2_projection_turn_items "
                        "WHERE run_id=? AND type='error'", (run,))
    reset = max((reset_time(json.loads(row[0]).get('failure'), probe['at']) or 0 for row in errors), default=0)
    return 'failed', None, reset


def look(db, master, now, probe=None):
    """Читаем только сведения о треде и ошибки провайдера. Тексты запросов не нужны."""
    row = db.execute('SELECT payload_json FROM orchestration_v2_projection_threads WHERE thread_id=? '
                     'AND archived_at IS NULL AND deleted_at IS NULL', (master,)).fetchone()
    if not row:
        raise LookupError('master thread')
    payload = json.loads(row[0])
    runs = db.execute('SELECT run_id, status, completed_at, requested_at FROM orchestration_v2_projection_runs '
                      'WHERE thread_id=? AND (completed_at IS NULL OR completed_at >= ?)',
                      (master, iso(now - WINDOW - 1)))
    busy = False
    failures = []
    for run, status, completed, requested in runs:
        if status not in TERMINAL:
            busy = True
        if status != 'failed':
            continue
        at = _unix(completed or requested)
        if at is None or not now - WINDOW <= at <= now:
            continue
        errors = db.execute("SELECT payload_json FROM orchestration_v2_projection_turn_items "
                            "WHERE run_id=? AND type='error'", (run,))
        for item in errors:
            failure = json.loads(item[0]).get('failure')
            if is_capacity(failure):
                failures.append({'at': at, 'reset': reset_time(failure, at)})
                break
    status, pending, reset = probe_status(db, probe)
    return {'master': master, 'selection': payload['modelSelection'], 'project': payload.get('projectId'),
            'busy': busy, 'failures': failures, 'probe': status, 'probe_run': pending, 'probe_reset': reset}


def decide(state, view, primary, fallback, now):
    """За один запуск планируем одно действие. Состояние сохраняется только после успеха."""
    current = view['selection']
    idle = {'active': False, 'since': now}
    if not state.get('active'):
        if canonical_selection(current) != canonical_selection(primary):
            return 'manual', state
        recent = [item for item in view['failures'] if item['at'] > state.get('since', 0)]
        if len(recent) < ENTER_AFTER:
            return 'idle', state
        if view['busy']:
            return 'busy', state
        return 'enter', {'active': True, 'master': view['master'], 'primary': primary, 'fallback': fallback,
                         'since': now, 'last_probe': now, 'ok': 0, 'fails': 0, 'hold_until': hold_until(recent, now)}

    # Ротация может сменить тред, сохранив модель. Ручной выбор в UI не переопределяем.
    if (canonical_selection(current) != canonical_selection(fallback)
            or canonical_selection(state.get('fallback')) != canonical_selection(fallback)
            or canonical_selection(state.get('primary')) != canonical_selection(primary)):
        return 'release', idle
    state = {**state, 'master': view['master']}
    probe = state.get('probe')
    if probe:
        if view['probe'] == 'pending' and now - probe['at'] < PROBE_TIMEOUT:
            return 'pending', state
        success = view['probe'] == 'ok'
        reset = view.get('probe_reset')
        return 'finish', {**state, 'probe': None, 'last_probe': now,
                          'ok': state['ok'] + 1 if success else 0, 'fails': 0 if success else state['fails'] + 1,
                          'hold_until': hold_until([{'reset': reset}], now)}
    if state['ok'] >= PROBES_TO_RETURN:
        return ('busy', state) if view['busy'] else ('return', idle)
    period = min(PROBE_EVERY * (state['fails'] + 1), PROBE_EVERY_MAX)
    if now - state['last_probe'] >= period and now >= (state.get('hold_until') or 0):
        return 'probe', state
    return 'active', state


def start_probe(view, primary, now):
    thread = f'failover-probe:{uuid4()}'
    dispatch('thread.create', thread, thread + ':create', projectId=view['project'], title='Проверка основной модели',
             modelSelection=primary, runtimeMode='approval-required', interactionMode='default',
             branch=None, worktreePath=None, createdBy='system', creationSource='server')
    key = thread + ':probe'
    try:
        dispatch('message.dispatch', thread, key, messageId=key, text=PROBE_PROMPT, attachments=[],
                 createdBy='user', creationSource='server', dispatchMode={'type': 'queue_after_active'})
    except Exception:
        dispatch('thread.archive', thread, thread + ':archive')
        raise
    return {'thread': thread, 'at': now}


def finish_probe(probe, pending):
    thread = probe['thread']
    if pending:
        run, status = pending
        if status == 'queued':
            dispatch('queued-run.cancel', thread, thread + ':cancel', runId=run)
        else:
            dispatch('run.interrupt', thread, thread + ':stop', runId=run, reason='probe timeout')
    dispatch('thread.archive', thread, thread + ':archive')


def tell(action):
    text = ('Два сбоя провайдера за 10 минут. Переключил мастера на запасную модель. '
            'Проверьте незавершённые запросы, повторной отправки нет.' if action == 'enter'
            else 'Три проверки прошли подряд. Вернул мастера на основную модель.')
    try:
        subprocess.run([str(ROOT / 'tg-send'), text], check=True, capture_output=True, timeout=30,
                       env={**os.environ, 'TG_SEND_ORIGIN': 'service'})
    except (OSError, subprocess.SubprocessError) as error:
        print('tg-send', type(error).__name__, file=sys.stderr)


def plan(configured, state, now):
    master, primary, fallback = configured
    with projection() as db:
        view = look(db, master, now, state.get('probe'))
    action, updated = decide(state, view, primary, fallback, now)
    return action, updated, view


def tick(now=None, dry_run=False):
    now = time.time() if now is None else now
    configured = settings(read_json(CONFIG, {}))
    if configured is None:
        return 'disabled'
    if dry_run:
        return plan(configured, read_json(STATE, {}), now)[0]
    if os.geteuid() == 0:
        raise PermissionError('run as service user')
    master, primary, fallback = configured
    try:
        with lock(LOCK, nonblocking=True):
            state = read_json(STATE, {})
            action, updated, view = plan(configured, state, now)
            if action in ('enter', 'return'):
                # Проверяем маршрут и ход ещё раз под тем же замком, что используют мост и ротация.
                with lock(ROUTE_LOCK, nonblocking=True):
                    if settings(read_json(CONFIG)) != configured or plan(configured, state, now)[0] != action:
                        return 'deferred'
                    target = fallback if action == 'enter' else primary
                    kind = ('thread.model-selection.set' if primary['instanceId'] == fallback['instanceId']
                            else 'provider.switch')
                    dispatch(kind, master, f'failover:{uuid4()}', modelSelection=target)
                    with projection() as db:
                        actual = look(db, master, now)['selection']
                    if canonical_selection(actual) != canonical_selection(target):
                        raise RuntimeError('selection not verified')
                    write_json(STATE, updated)
                tell(action)
            else:
                if action == 'probe':
                    updated['probe'] = start_probe(view, primary, now)
                if action in ('finish', 'release') and state.get('probe'):
                    finish_probe(state['probe'], view['probe_run'])
                if state != updated:
                    write_json(STATE, updated)
            return action
    except BlockingIOError:
        return 'locked'


def configure(pair):
    """Меняем только политику. Модель и основной тред остаются прежними."""
    if os.geteuid() == 0:
        raise PermissionError('run as service user')
    with lock(LOCK, nonblocking=True), lock(ROUTE_LOCK, nonblocking=True), lock(CONFIG_LOCK, nonblocking=True):
        config = read_json(CONFIG)
        if pair:
            if not all(part and not any(c.isspace() for c in part) for part in pair):
                raise ValueError('invalid model')
            fallback = {'instanceId': pair[0], 'model': pair[1], 'options': []}
            config['model_failover'] = {'enabled': True, 'fallback': fallback}
            settings(config)
        else:
            config['model_failover'] = {'enabled': False, 'fallback': None}
        write_json(CONFIG, config)
        return 'enabled' if pair else 'disabled'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--dry-run', action='store_true', help='Показать решение без действий')
    mode.add_argument('--enable', nargs=2, metavar=('INSTANCE_ID', 'MODEL'), help='Включить запасную модель')
    mode.add_argument('--disable', action='store_true', help='Остановить автоматическую смену моделей')
    args = parser.parse_args(argv)
    try:
        if args.enable or args.disable:
            result = configure(args.enable)
        else:
            result = tick(dry_run=args.dry_run)
        print(json.dumps({'failover': result}))
    except (OSError, ValueError, LookupError, RuntimeError, sqlite3.Error, subprocess.SubprocessError,
            TypeError, AttributeError) as error:
        print('model_failover', type(error).__name__, file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())
