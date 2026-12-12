#!/usr/bin/env python3
"""Диагностика T3 без перезапуска процессов и изменения системных настроек."""
import argparse
from collections import namedtuple
import http.client
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import time

from rotation_common import (CONFIG, PRIVATE, ROOT, T3_DB, lock, projection, read_json, timestamp, write_json)

STATE = PRIVATE / 'health-watchdog-state.json'
TG_SEND = str(ROOT / 'tg-send')
SERVICES = ('tochi-t3.service', 'tochi-notify.service', 'tochi-bridge.service', 'tochi-rotate.timer')
FAILOVER_MAX = 2 * 3600
RECEIPT_MAX = 30 * 60
MASTER_AGE_MAX = 15 * 3600
MASTER_TURN_MAX = 10 * 60
MASTER_TURN_QUEUED = 5 * 60
DISK_MIN_FREE = 0.15
INODE_MIN_FREE = 0.10
SWAP_MAX_USED = 0.80
RESTART_LOOP = 3
COOLDOWN = 4 * 3600
RECOVER_CONFIRM = 2
CONFIRM_LIVENESS = 2
Result = namedtuple('Result', 'key label ok detail confirm cooldown', defaults=(None,))


def ok(key, label, detail=''):
    return Result(key, label, True, detail, 1)


def fail(key, label, detail, confirm=1, cooldown=None):
    return Result(key, label, False, detail, confirm, cooldown)


def ago(seconds):
    seconds = max(0, int(seconds))
    if seconds < 90:
        return f'{seconds} с'
    if seconds < 90 * 60:
        return f'{seconds // 60} мин'
    hours, minutes = divmod(seconds // 60, 60)
    return f'{hours} ч {minutes} мин' if hours < 48 else f'{hours // 24} сут'


def sh(*command, env=None, timeout=20):
    return subprocess.run(command, capture_output=True, text=True, timeout=timeout,
                          env={**os.environ, **(env or {})}).stdout


def parse_show(text):
    """`systemctl show -p Id -p ActiveState -p NRestarts ...` -> {unit: {свойство: значение}}."""
    units = {}
    for block in text.strip().split('\n\n'):
        props = dict(line.split('=', 1) for line in block.splitlines() if '=' in line)
        if props.get('Id'):
            units[props['Id']] = props
    return units


def systemd_units(run=sh):
    return parse_show(run('systemctl', 'show', '-p', 'Id', '-p', 'ActiveState', '-p', 'NRestarts',
                          '-p', 'Result', *SERVICES, 'tochi-rotate.service'))


def check_services(units, previous_restarts):
    results, restarts = [], {}
    for name in SERVICES:
        unit = units.get(name, {})
        key = f'svc:{name}'
        count = int(unit.get('NRestarts') or 0)
        if unit:
            restarts[name] = count
        grown = count - previous_restarts.get(name, count)
        if unit.get('ActiveState') != 'active':
            results.append(fail(key, name, 'служба недоступна или выключена', CONFIRM_LIVENESS))
        elif grown >= RESTART_LOOP:
            results.append(fail(key, name, f'за один интервал было перезапусков {grown}'))
        elif name.endswith('.timer') and units.get('tochi-rotate.service', {}).get('Result') not in (None, '', 'success'):
            results.append(fail(key, name, 'последняя проверка ротации завершилась ошибкой', CONFIRM_LIVENESS))
        else:
            results.append(ok(key, name))
    return results, restarts


def check_t3():
    # Прямое локальное соединение без перенаправлений и HTTP-прокси из окружения.
    key, label = 'http:t3', 'Веб-сервер T3'
    conn = http.client.HTTPConnection('127.0.0.1', 3774, timeout=5)
    try:
        conn.request('GET', '/.well-known/t3/environment')
        response = conn.getresponse()
        if response.status != 200:
            return fail(key, label, f'HTTP {response.status}', CONFIRM_LIVENESS)
        env = json.loads(response.read(65536))
        if not isinstance(env, dict) or env.get('orchestrationProtocolVersion') != 2:
            return fail(key, label, 'неизвестная версия протокола', CONFIRM_LIVENESS)
        return ok(key, label, 'HTTP 200')
    except (OSError, ValueError, http.client.HTTPException):
        return fail(key, label, 'нет ответа на 127.0.0.1:3774', CONFIRM_LIVENESS)
    finally:
        conn.close()


def check_receipts(now, path):
    key, label = 'delivery:receipts', 'Квитанции доставки'
    if not path.is_file():
        return fail(key, label, 'нет базы доставки', CONFIRM_LIVENESS)
    with projection(path) as db:
        count, oldest = db.execute("SELECT COUNT(*), MIN(updated) FROM deliveries WHERE status='manual_review'").fetchone()
    if count and oldest is not None and now - oldest >= RECEIPT_MAX:
        return fail(key, label, f'нужна ручная проверка {count} сообщений, самое старое ждёт {ago(now - oldest)}')
    return ok(key, label, f'ждут проверки {count}')


def check_failover(now, path, config=None):
    key, label = 'model:failover', 'Запасная модель'
    if config is not None and (config.get('model_failover') or {}).get('enabled') is not True:
        return ok(key, label, 'автоматическая замена выключена')
    state = read_json(path, {})
    if not state.get('active'):
        return ok(key, label, 'автоматическая замена не активна')
    age = now - state['since']
    if age >= FAILOVER_MAX:
        return fail(key, label, f'мастер на запасной модели уже {ago(age)}')
    return ok(key, label, f'активна {ago(age)}')


def check_master(config, now, path=T3_DB):
    """Не включаем в отчёт названия тредов, команды и содержимое сообщений."""
    master = config.get('master_thread')
    if not master or not path.is_file():
        return [fail('master', 'Мастер', 'нет master_thread или базы T3', CONFIRM_LIVENESS)]
    with projection(path) as db:
        row = db.execute('SELECT created_at FROM orchestration_v2_projection_threads WHERE thread_id=? '
                         'AND archived_at IS NULL AND deleted_at IS NULL', (master,)).fetchone()
        if not row:
            return [fail('master', 'Мастер', 'нет открытого треда в T3', CONFIRM_LIVENESS)]
        age = now - timestamp(row[0])
        running = db.execute("SELECT COALESCE(json_extract(payload_json,'$.startedAt'),requested_at) "
                             "FROM orchestration_v2_projection_runs WHERE thread_id=? AND status='running' "
                             "ORDER BY ordinal DESC LIMIT 1", (master,)).fetchone()
        queued = db.execute("SELECT COUNT(*) FROM orchestration_v2_projection_runs "
                            "WHERE thread_id=? AND status='queued'", (master,)).fetchone()[0]
    results = [ok('master', 'Мастер')]
    key, label = 'master:age', 'Ротация мастера'
    if age >= MASTER_AGE_MAX:
        results.append(fail(key, label, f'треду уже {ago(age)}, проверьте ротацию', CONFIRM_LIVENESS))
    else:
        results.append(ok(key, label, f'возраст {ago(age)}'))
    elapsed = now - timestamp(running[0]) if running else 0
    key, label = 'master:turn', 'Ход мастера'
    detail = f'идёт {ago(elapsed)}, в очереди {queued}' if running else f'в очереди {queued}'
    if elapsed >= (MASTER_TURN_QUEUED if queued else MASTER_TURN_MAX):
        results.append(fail(key, label, detail, CONFIRM_LIVENESS))
    else:
        results.append(ok(key, label, detail))
    return results


def check_disk(stat=None):
    stat = stat or os.statvfs(ROOT)
    free = stat.f_bavail / stat.f_blocks
    inodes = stat.f_favail / stat.f_files if stat.f_files else 1
    return [(ok if value >= limit else fail)(key, label, f'свободно {value:.0%}, порог {limit:.0%}')
            for key, label, value, limit in [('disk:space', 'Диск', free, DISK_MIN_FREE),
                                            ('disk:inodes', 'Свободные inode', inodes, INODE_MIN_FREE)]]


def check_swap(meminfo=None):
    meminfo = Path('/proc/meminfo').read_text() if meminfo is None else meminfo
    fields = {line.split(':')[0]: int(line.split()[1]) for line in meminfo.splitlines() if line.startswith('Swap')}
    total, free = fields.get('SwapTotal', 0), fields.get('SwapFree', 0)
    if not total:
        return ok('swap', 'Swap', 'отключён')
    used = 1 - free / total
    return (fail if used > SWAP_MAX_USED else ok)('swap', 'Swap', f'занято {used:.0%}')


def collect(now, state, private=PRIVATE):
    try:
        units = systemd_units()
    except (OSError, subprocess.SubprocessError):
        units = {}
    results, restarts = check_services(units, state.get('restarts', {}))
    for key, label, probe in (
        ('http:t3', 'Веб-сервер T3', check_t3),
        ('master', 'Мастер', lambda: check_master(read_json(CONFIG, {}), now)),
        ('model:failover', 'Запасная модель', lambda: check_failover(
            now, private / 'model-failover.json', read_json(CONFIG, {}))),
        ('delivery:receipts', 'Квитанции доставки', lambda: check_receipts(now, private / 'delivery.sqlite')),
        ('disk', 'Диск', check_disk),
        ('swap', 'Swap', check_swap),
    ):
        try:
            item = probe()
            results.extend(item if isinstance(item, list) else [item])
        except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error) as error:
            results.append(fail(key, label, f'не удалось проверить ({type(error).__name__})', CONFIRM_LIVENESS))
    return results, restarts


def decide(results, state, now, cooldown=COOLDOWN, recover_confirm=RECOVER_CONFIRM):
    """Ограничиваем частоту повторов. Обновляем время отправки только при успехе."""
    previous = state.get('checks', {})
    sent, unsent, confirmed, recovered, due = {}, {}, [], [], False
    for result in results:
        prev = previous.get(result.key, {})
        if result.ok:
            if prev.get('alerted'):
                ok_streak = prev.get('ok_streak', 0) + 1
                if ok_streak < recover_confirm:
                    pending_rec = {**prev, 'ok_streak': ok_streak}
                    sent[result.key] = pending_rec
                    unsent[result.key] = pending_rec
                else:
                    recovered.append(result)
                    unsent[result.key] = prev  # сообщение о восстановлении не ушло: повторим в следующий прогон
            continue
        entry = {'since': prev.get('since', now), 'fails': prev.get('fails', 0) + 1, 'alerted': prev.get('alerted')}
        unsent[result.key] = entry
        if entry['fails'] < result.confirm:
            sent[result.key] = entry
            continue
        confirmed.append((result, entry))
        limit = cooldown if result.cooldown is None else result.cooldown
        repeat_due = (not entry['alerted']) or (bool(limit) and now - entry['alerted'] >= limit)
        due = due or repeat_due
        sent[result.key] = {**entry, 'alerted': now}
    if not (due or recovered):
        return None, {'checks': unsent}, {'checks': unsent}
    lines = []
    if confirmed:
        count = len(confirmed)
        word = 'проблема' if count == 1 else 'проблемы' if count < 5 else 'проблем'
        lines.append(f'🚨 **Точи обнаружил {count} {word}**' if due else f'⚠️ **Остаётся {count} {word}**')
        lines.append('')
        for result, entry in confirmed:
            lasting = f' Длится {ago(now - entry["since"])}.' if now - entry['since'] >= 600 else ''
            lines.append(f'- {result.label} · {result.detail}.{lasting}')
    if recovered:
        if lines:
            lines.append('')
        lines.append('✅ **Снова работает** · ' + ', '.join(result.label for result in recovered))
    return '\n'.join(lines), {'checks': sent}, {'checks': unsent}


def send(text):
    try:
        subprocess.run([TG_SEND, text], capture_output=True, timeout=45, check=True,
                       env={**os.environ, 'TG_SEND_ORIGIN': 'service'})
    except (OSError, subprocess.SubprocessError) as error:
        print('tg-send', type(error).__name__, file=sys.stderr)
        return False
    return True


def run(dry_run, now):
    state = read_json(STATE, {})
    results, restarts = collect(now, state)
    message, sent, unsent = decide(results, state, now)
    for result in results:
        if dry_run or not result.ok:
            print('ok' if result.ok else 'FAIL', result.key, result.detail)
    if dry_run:
        return 0
    delivered = not message or send(message)
    write_json(STATE, {**(sent if delivered else unsent), 'restarts': restarts, 'ran': now})
    return 0 if delivered else 1


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--dry-run', action='store_true', help='Показать результаты без отправки и записи')
    args = parser.parse_args(argv)
    if args.dry_run:
        return run(True, time.time())
    if os.geteuid() == 0:
        parser.error('Запускайте от пользователя сервиса')
    try:
        with lock(STATE.with_suffix('.lock'), nonblocking=True):
            return run(False, time.time())
    except BlockingIOError:
        return 0


if __name__ == '__main__':
    sys.exit(main())
