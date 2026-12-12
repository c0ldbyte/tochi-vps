#!/usr/bin/env python3
"""Проверить опрос Telegram и очередь личных сообщений."""
import argparse
import os
import subprocess
import sys
import time

from rotation_common import CONFIG, PRIVATE, ROOT, lock, pending_inputs, projection, read_json


def stale(private, now):
    heartbeat = private / 'getupdates.heartbeat'
    return not heartbeat.is_file() or now - heartbeat.stat().st_mtime > 120


def check(private=PRIVATE, now=None, dry_run=False):
    now = time.time() if now is None else now
    if dry_run:
        return stale(private, now)
    with lock(private / 'watchdog.lock', nonblocking=True):
        if not stale(private, now):
            return False
        last = private / 'watchdog.alert'
        if last.is_file() and now - last.stat().st_mtime < 1800:
            return False
        subprocess.run([str(ROOT / 'tg-send'), '⚠️ Мост Telegram больше двух минут не вызывал getUpdates. Проверьте tochi-bridge.service.'],
                       check=True, timeout=45, capture_output=True, env={**os.environ, 'TG_SEND_ORIGIN': 'service'})
        last.touch(mode=0o600)
        os.utime(last, (now, now))
        return True


def check_queue(private=PRIVATE, now=None, dry_run=False):
    from master_queue import queue_backlog
    now = time.time() if now is None else now
    config = read_json(CONFIG, {})
    threshold = config.get('queue_alert_after_sec', 0)
    if type(threshold) not in (int, float) or threshold <= 0:
        return False
    pending = pending_inputs(private / 'pending.json')
    if not pending:
        return False
    import tglib
    owner = tglib.OWNER_ID
    path = private / 'delivery.sqlite'
    replacements = {}
    if path.is_file():
        with projection(path) as db:
            replacements = dict(db.execute('SELECT run_id,replacement_run_id FROM compensated_runs '
                                           'WHERE replacement_run_id IS NOT NULL'))
    backlog = queue_backlog(config['master_thread'], pending, replacements, owner, now, threshold)
    if not backlog or dry_run:
        return bool(backlog)

    from delivery import Outbox
    run_id, minutes, count = backlog
    box = Outbox(path)
    if not box.reserve_queue_alert(run_id):
        return False
    try:
        tglib.send_text(owner, f'Мастер занят {minutes} мин. Сообщений в очереди — {count}.')
    except tglib.TelegramError as error:
        if error.rejected:
            box.release_queue_alert(run_id)
        raise
    box.sent(f'progress:{run_id}')
    return True


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true', help='Показать проблемы без отправки и записи')
    args = parser.parse_args(argv)
    if os.geteuid() == 0 and not args.dry_run:
        parser.error('Запускайте от пользователя сервиса')
    failed = False
    for name, probe in [('getUpdates', check), ('queue', check_queue)]:
        try:
            problem = probe(dry_run=args.dry_run)
            if args.dry_run:
                print(name, 'WARN' if problem else 'ok')
        except BlockingIOError:
            continue
        except Exception as error:  # Никогда не печатаем содержимое ответа Telegram.
            print(name, type(error).__name__, file=sys.stderr)
            failed = True
    return int(failed)


if __name__ == '__main__':
    sys.exit(main())
