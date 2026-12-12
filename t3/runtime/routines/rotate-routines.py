#!/usr/bin/env python3
"""Rebind enabled schedules independently of the previous routine thread's provider."""
import argparse
import os
import sys
from datetime import datetime
from pathlib import Path
from uuid import uuid4

sys.path.insert(0, os.environ.get('TOCHI_ROTATION_ROOT', str(Path(__file__).resolve().parents[1])))
from rotation_common import (
    CONFIG, CONFIG_LOCK, PRIVATE, ensure_thread, local_zone, lock, migrate_schedules, projection,
    read_json, schedule_count, schedule_runs, schedules, thread_info, verify_schedules, write_json,
)
from routines_lib import HERE, NOTIFY_CFG, exclude_from_telegram, routine_model

STATE = Path(read_json(CONFIG, {}).get('routines_state_file') or HERE / 'routines-state.json')
ATTEMPT = STATE.with_name('routines-rotation-attempt.json')
LOCAL_ZONE = local_zone()


def facts():
    state = read_json(STATE)
    with projection() as db:
        info = thread_info(db, state['thread'])
        if info is None:
            raise RuntimeError('current routine thread missing from T3 projection')
        count = schedule_count(db, state['threads'])
    return state, info, count


def publish(attempt):
    new = attempt['new']
    with lock(CONFIG_LOCK):
        state = read_json(STATE)
        if state['thread'] not in (attempt['old'], new):
            raise RuntimeError('routines route changed concurrently')
        notifications = read_json(NOTIFY_CFG)
        if new not in notifications['exclude_thread_ids']:
            raise RuntimeError('successor missing from delivery exclusions')
        tasks = schedules()
        verify_schedules(tasks, attempt['sources'], new, attempt['tasks'])
        fired = schedule_runs(tasks, attempt['tasks'])
        if fired:
            print({'rotation': 'routines schedules fired during transfer', 'runs': fired}, flush=True)
        cfg = read_json(CONFIG)
        # The state file is the commit point read by tg-send. Staged config changes
        # are ignored for known routine generations until this file is replaced.
        cfg['tg_send_allowed_threads'] = [
            thread for thread in cfg.get('tg_send_allowed_threads', [])
            if thread not in (*attempt['sources'], new)
        ] + [new]
        write_json(CONFIG, cfg)
        write_json(STATE, {'thread': new, 'threads': [*attempt['sources'], new],
                           'at': attempt['at'], 'transfer_runs': fired})
        if read_json(CONFIG)['tg_send_allowed_threads'] != cfg['tg_send_allowed_threads'] or read_json(STATE)['thread'] != new:
            raise RuntimeError('routines publication not confirmed')
    ATTEMPT.unlink()


def rotate(now, dry_run):
    if not STATE.exists() and not ATTEMPT.exists():
        print({'rotation': 'routines not configured'}, flush=True)
        return
    state, info, count = facts()
    attempt = read_json(ATTEMPT)
    selection = attempt['selection'] if attempt else routine_model(now, config=read_json(CONFIG), current=info.get('selection'))[2]
    print({'rotation': 'routines evaluation', 'thread': state['thread'], 'tasks': count,
           'phase': attempt and attempt['phase'], 'successor': attempt and attempt['new'],
           'model_selection': selection}, flush=True)
    if dry_run:
        return
    if not attempt:
        if not count:
            return
        attempt = {'old': state['thread'], 'new': 'routines:' + str(uuid4()),
                   'selection': selection, 'sources': state['threads'], 'tasks': {},
                   'phase': 'prepare', 'at': now.isoformat(timespec='seconds')}
        write_json(ATTEMPT, attempt)
    if state['thread'] not in (attempt['old'], attempt['new']):
        raise RuntimeError('routines route changed while transfer was pending')
    exclude_from_telegram(attempt['new'], restart=False, path=NOTIFY_CFG, lock_path=CONFIG_LOCK)
    ensure_thread(attempt, info, f'Точи · Рутины · {now:%d.%m %H:%M}')
    attempt['phase'] = 'schedules'
    write_json(ATTEMPT, attempt)
    migrate_schedules(attempt, ATTEMPT, attempt['sources'])
    attempt['phase'] = 'publishing'
    write_json(ATTEMPT, attempt)
    publish(attempt)
    print({'rotation': 'routines published', 'thread': attempt['new'], 'tasks': len(attempt['tasks'])}, flush=True)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--dry-run', action='store_true')
    parser.add_argument('--as-of', help='ISO-время для выбора модели')
    args = parser.parse_args()
    now = datetime.fromisoformat(args.as_of) if args.as_of else datetime.now(LOCAL_ZONE)
    if args.dry_run:
        rotate(now, dry_run=True)
        return
    try:
        with lock(PRIVATE / 'routines-rotation.lock', nonblocking=True):
            rotate(now, dry_run=False)
    except BlockingIOError:
        print('routines rotation lock busy', flush=True)


if __name__ == '__main__':
    main()
