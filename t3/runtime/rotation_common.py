"""Shared state and T3 schedule operations for both rotation jobs."""
import fcntl
import json
import os
import re
import sqlite3
import subprocess
import time
from bisect import bisect_left
from uuid import uuid4
from contextlib import contextmanager
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flow_cards import atomic
from flow_store import digest, encoded

ROOT = Path(__file__).resolve().parent
PRIVATE = ROOT / '.private'
CONFIG = ROOT / 'config.json'
ROUTE_LOCK = PRIVATE / 'master-route.lock'
CONFIG_LOCK = PRIVATE / 'rotation-config.lock'
T3_DB = Path.home() / '.t3/userdata/statev2.sqlite'
NODE = Path.home() / '.local/bin/node'
SCHEDULE_FIELDS = ('id', 'title', 'prompt', 'enabled', 'schedule', 'projectId', 'workspaceStrategy',
                   'modelSelection', 'runtimeMode', 'interactionMode', 'createdBy', 'creationSource')
TERMINAL = {'completed', 'interrupted', 'failed', 'cancelled', 'rolled_back'}


def canonical(value):
    return encoded(value).encode()


def canonical_selection(selection):
    # Some T3 versions omit an empty options list. Keep actual values and types exact.
    if isinstance(selection, dict):
        selection = {'options': [], **selection}
    return canonical(selection)


def read_json(path, default=None):
    try:
        return json.loads(path.read_text())
    except FileNotFoundError:
        return default


def local_zone(config_path=None):
    """Use the service timezone, then the installation profile, then UTC."""
    name = os.environ.get('TZ')
    if not name:
        try:
            name = read_json(config_path or CONFIG, {}).get('timezone')
        except (AttributeError, OSError, ValueError):
            name = None
    try:
        return ZoneInfo(name or 'UTC')
    except (TypeError, ValueError, ZoneInfoNotFoundError):
        return ZoneInfo('UTC')


DELIVERY_DB = PRIVATE / 'delivery.sqlite'
# Вызов tg-send как команды: в начале строки, после ; && | ( или внутри `bash -c '…'`. echo "tg-send …" не вызов.
TG_SEND_PLAIN = re.compile(r"""(?:^|[;&|\n(]\s*)(?:(?:\S*/)?(?:bash|sh|zsh)\s+-l?c\s+['"]\s*)?(?:\S*/)?tg-send(?=\s|$)(?!\s+(?:--help|-h)\b)""", re.M)


def delivery_rows(query, args=(), path=None, *, table='deliveries'):
    """Строки базы доставки моста, только чтение. Базы нет - пусто."""
    path = Path(path or DELIVERY_DB)
    if not path.exists():
        return []
    db = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=5)
    try:
        # Outbox and tg-send share a database, but create their own tables
        # lazily. Either side may be first on a new installation.
        if not db.execute("SELECT 1 FROM sqlite_schema WHERE type='table' AND name=?", (table,)).fetchone():
            return []
        return db.execute(query, args).fetchall()
    finally:
        db.close()


def delivered_runs(runs=None, path=None):
    """Ходы, финал которых дошёл до Telegram: мостом (в том числе запасным способом) или ручной досылкой.
    Одна проверка для уведомителя, сводки при ротации, журнала Linear и недельного отчёта."""
    wanted = None if runs is None else set(runs)
    if wanted is not None and not wanted:
        return set()
    found = set()
    for run, payload, status in delivery_rows(
            "SELECT run_id, payload, status FROM deliveries WHERE status IN ('sent', 'fallback_sent')", path=path):
        if wanted is not None and run not in wanted:
            continue
        try:
            data = json.loads(payload)
        except ValueError:
            continue
        if reached(data, status):
            found.add(run)
    return found


def reached(data, status):
    """Запись доставки означает, что до владельца дошёл текст: отметка 👍 и пустой план отправки текстом не считаются."""
    if status == 'fallback_sent' or data.get('source') == 'manual_telegram_delivery':
        return True
    return any(step.get('method') != 'setMessageReaction' for step in data.get('deliveries') or [] if isinstance(step, dict))


def master_senders():
    """Треды, чьи tg-send считаются словами мастера: действующий мастер и прежние (архив ротаций)."""
    try:
        known = {master_route()}
    except (OSError, ValueError, KeyError):
        known = set()
    try:
        known |= set(json.loads((PRIVATE / 'rotation-archives.json').read_text()))
    except (OSError, ValueError, TypeError):
        pass
    return known


def tg_send_receipts(since=0, path=None, extra=()):
    """Подтверждённые отправки мастера через tg-send в личку владельца: [(время unix, message_id)], по возрастанию.

    Источник - журнал исходящих моста (flow_outgoing): запись получает state='sent' только после ответа
    Telegram, поэтому упавший вызов и простое упоминание tg-send в команде сюда не попадают.
    Берём только отправки мастера. Часть провайдеров не указывает тред в квитанции. По этой причине пустой
    отправитель допускается; сторожа и таймеры помечают свои отправки origin='service' и отбрасываются, как и
    квитанции других тредов (рутины, проверяющие): иначе чужая отправка, совпавшая по времени с командой
    мастера, выдала бы её за сообщение владельцу. extra - треды, которые вызывающий
    тоже считает мастерскими (недельный отчёт знает старых мастеров, которых нет в архиве ротаций)."""
    owner = int((PRIVATE / 'owner_id').read_text().strip())
    masters = master_senders() | set(extra)
    found = []
    for source, result, updated in delivery_rows(
            "SELECT source, result, updated FROM flow_outgoing WHERE state='sent' AND CAST(updated AS REAL) >= ?", (since,), path, table="flow_outgoing"):
        try:
            origin = json.loads(source)
            if 'sender_thread' not in origin or origin.get('origin') == 'service':   # ключ ставит только tg-send
                continue
            sender = origin.get('sender_thread')
            if sender and sender not in masters and not str(sender).startswith('rotation:'):
                continue
            answer = json.loads(result)
            for part in (answer if isinstance(answer, list) else [answer]):   # длинный текст уходит несколькими сообщениями
                if (part.get('chat') or {}).get('id') == owner:
                    found.append((float(updated), part.get('message_id')))
        except (ValueError, TypeError, AttributeError):
            continue
    return sorted(found, key=lambda pair: pair[0])


def tg_send_stamps(since=0, path=None, extra=()):
    """Моменты подтверждённых отправок мастера в личку владельца (unix, по возрастанию)."""
    return sorted({stamp for stamp, _message in tg_send_receipts(since, path, extra)})


def tg_send_message_ids(since=0, path=None):
    """Номера сообщений Telegram, которые мастер отправил владельцу через tg-send."""
    return {message for _stamp, message in tg_send_receipts(since, path) if message is not None}


def _stamp(value):
    try:
        return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()
    except (AttributeError, ValueError):
        return None


def told_by_command(item, stamps=None):
    """Команда хода отправила сообщение владельцу через tg-send.

    Доказательство - квитанция отправки (stamps из tg_send_stamps) за время работы команды: упоминание tg-send
    (grep, echo, --help) и упавшая отправка сообщением не считаются. stamps=None значит, что квитанции
    недоступны; тогда верим только явному коду выхода 0. Неизвестный исход считаем «не отправлено»:
    повтор сообщения лучше его потери."""
    if not TG_SEND_PLAIN.search(item.get('input') or ''):
        return False
    if stamps is None:
        return item.get('exitCode') == 0
    if item.get('exitCode') not in (None, 0):   # команда упала: совпавшая по времени квитанция не её
        return False
    start, end = _stamp(item.get('startedAt')), _stamp(item.get('completedAt') or item.get('updatedAt'))
    if start is None or end is None:
        return False
    place = bisect_left(stamps, start - 2)
    return place < len(stamps) and stamps[place] <= end + 5


def result_runs(rows):
    """Дочерний тред исполнителя -> ходы мастера, где мастер получал его итог, по порядку. rows: (ход, тип, запись).

    Итог приходит дважды: отчётом самого исполнителя (t3_thread_send, user_message с senderThreadId) и уведомлением
    T3 о завершении. владельцу мастер обычно пишет в первом ходе, а второй закрывает [[ack]]: судить по одному нельзя."""
    found = {}
    for run, kind, item in rows:
        child = None
        if kind == 'notification':
            child = (item.get('source') or {}).get('childThreadId')
        elif kind == 'user_message' and item.get('createdBy') == 'agent':
            child = item.get('senderThreadId')
        if child and run not in found.setdefault(child, []):
            found[child].append(run)
    return found


def result_fate(runs, told, sent, finals):
    """Что стало с итогом исполнителя в ходах мастера runs: 'none' (мастер его не получал), 'sent' (владелец получил),
    'silent' (все ходы закрыты [[ack]]) или 'text' (мастер ответил текстом, доставка не подтверждена)."""
    if not runs:
        return 'none'
    if any(run in told or run in sent for run in runs):
        return 'sent'
    if all(finals.get(run, '[[ack]]') in ('', '[[ack]]') for run in runs):
        return 'silent'
    return 'text'


def master_route():
    return read_json(CONFIG)['master_thread']


def write_json(path, value):
    atomic(path, (json.dumps(value, ensure_ascii=False, indent=2) + '\n').encode())


@contextmanager
def lock(path, *, shared=False, nonblocking=False):
    with path.open('a') as stream:
        flags = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        fcntl.flock(stream, flags | (fcntl.LOCK_NB if nonblocking else 0))
        yield


@contextmanager
def projection(path=None):
    path = path or T3_DB
    db = sqlite3.connect(f'file:{path}?mode=ro', uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    try:
        db.execute('BEGIN')
        yield db
    finally:
        db.close()


def timestamp(value):
    return datetime.fromisoformat(value.replace('Z', '+00:00')).timestamp()


@lru_cache(maxsize=1)
def rotation_token(_window):
    """A short-lived service credential. The notification session stays read-only."""
    binary = read_json(CONFIG).get('t3_bin', 't3')
    result = subprocess.run(
        [binary, 'auth', 'session', 'issue', '--scope', 'orchestration:read', '--scope', 'orchestration:operate',
         '--ttl', '5m', '--label', 'Tochi rotation', '--token-only'],
        capture_output=True, text=True, timeout=10,
    )
    token = result.stdout.strip()
    if result.returncode or not token or any(char.isspace() for char in token):
        raise RuntimeError('could not issue scoped T3 rotation credential')
    return token


class RpcNotSent(RuntimeError):
    pass


def rpc(method, payload):
    request = {'payload': payload}
    if method in ('orchestration.dispatchCommand', 'scheduledTasks.upsert'):
        try:
            request['token'] = rotation_token(int(time.monotonic() // 240))
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            raise RpcNotSent('T3 credential unavailable') from error
    try:
        result = subprocess.run([str(NODE), str(ROOT / 'rotation_rpc.mjs'), method],
                                input=canonical(request), capture_output=True, timeout=10)
    except OSError as error:
        raise RpcNotSent(method) from error
    if result.returncode:
        if result.returncode == 3:
            raise RpcNotSent(method)
        raise RuntimeError(f'{method}: RPC failed')
    return json.loads(result.stdout)


def dispatch(kind, thread, key, **fields):
    return rpc('orchestration.dispatchCommand', {
        'type': kind, 'threadId': thread, 'commandId': key, **fields,
    })


def command_status(db, thread, key, kind):
    row = db.execute(
        "SELECT status FROM orchestration_command_receipts WHERE command_id=? AND aggregate_id=? "
        "AND aggregate_kind='thread' AND command_type=?", (key, thread, kind)).fetchone()
    return row['status'] if row else None


def thread_info(db, thread):
    row = db.execute('SELECT payload_json, project_id, created_at, runtime_mode, interaction_mode '
                     'FROM orchestration_v2_projection_threads WHERE thread_id=? '
                     'AND deleted_at IS NULL AND archived_at IS NULL', (thread,)).fetchone()
    if row is None:
        return None
    return {**dict(row), 'selection': json.loads(row['payload_json'])['modelSelection']}


def ensure_thread(attempt, info, title):
    thread = attempt['new']
    command = thread + ':create'
    with projection() as db:
        actual = thread_info(db, thread)
        if actual is None and command_status(db, thread, command, 'thread.create') == 'rejected':
            command += ':' + str(uuid4())
    if actual is None:
        dispatch('thread.create', thread, command, projectId=info['project_id'],
                 title=title, modelSelection=attempt['selection'], runtimeMode=info['runtime_mode'],
                 interactionMode=info['interaction_mode'], branch=None, worktreePath=None,
                 createdBy='system', creationSource='server')
        with projection() as db:
            actual = thread_info(db, thread)
    if (actual is None or canonical_selection(actual['selection']) != canonical_selection(attempt['selection'])
            or any(actual[key] != info[key] for key in ('project_id', 'runtime_mode', 'interaction_mode'))):
        raise RuntimeError('successor configuration differs from the recorded configuration')


def send_message(thread, key, prompt, *, model=None):
    payload = {'modelSelection': model} if model is not None else {}
    return dispatch('message.dispatch', thread, key, messageId=key, text=prompt, attachments=[],
                    createdBy='user', creationSource='server',
                    dispatchMode={'type': 'queue_after_active'}, **payload)


def message_run(db, thread, key):
    return db.execute(
        'SELECT r.run_id,r.status,r.payload_json FROM orchestration_v2_projection_messages m '
        'JOIN orchestration_v2_projection_runs r USING(run_id) WHERE m.thread_id=? AND m.message_id=?',
        (thread, key)).fetchone()


def run_timing(db, run_id):
    run = db.execute(
        "SELECT requested_at,json_extract(payload_json,'$.startedAt'),completed_at "
        "FROM orchestration_v2_projection_runs WHERE run_id=?", (run_id,)).fetchone()
    if not run or not run[1] or not run[2]:
        return None
    asked, started, ended = map(timestamp, run)
    attempts = db.execute(
        "SELECT json_extract(payload_json,'$.startedAt'),json_extract(payload_json,'$.completedAt') "
        "FROM orchestration_v2_projection_run_attempts WHERE run_id=?", (run_id,)).fetchall()
    provider = [(timestamp(s), timestamp(e)) for s, e in attempts if s and e]
    item_timing = db.execute(
        "SELECT type,json_extract(payload_json,'$.startedAt'),json_extract(payload_json,'$.completedAt') "
        "FROM orchestration_v2_projection_turn_items WHERE run_id=? "
        "AND type IN ('assistant_message','command_execution','dynamic_tool','mcp_tool_call',"
        "'file_change','web_search')", (run_id,)).fetchall()
    first_output = min((timestamp(e) for _, _, e in item_timing if e), default=ended)
    return {
        't3_queue_seconds': round(max(0, started - asked), 3),
        'provider_attempts': len(attempts),
        'provider_attempt_seconds': round(sum(max(0, e - s) for s, e in provider), 3),
        'first_output_seconds': round(max(0, first_output - started), 3),
        'tool_seconds': round(sum(max(0, timestamp(e) - timestamp(s))
                                  for kind, s, e in item_timing if kind != 'assistant_message' and s and e), 3),
    }


def schedules():
    return {task['id']: task for task in rpc('scheduledTasks.subscribe', {})['tasks']}


PENDING_INPUTS = PRIVATE / 'pending.json'


def pending_inputs(path=PENDING_INPUTS):
    return read_json(path, {})


def awaits_dispatch(item):
    return item.get('stage') in ('preparing', 'ready', 'submitting') and not item.get('diagnostic')


def current_run(run, replacements):
    while run in replacements:
        run = replacements[run]
    return run


def schedule_count(db, sources):
    marks = ','.join('?' for _ in sources)
    return db.execute(
        f"SELECT count(*) FROM scheduled_tasks WHERE enabled AND thread_id IN ({marks}) "
        "AND (next_run_at IS NOT NULL OR json_extract(schedule_json,'$.type')='webhook')", sources
    ).fetchone()[0]


def routine_routes(state_path):
    """Return the published routine thread and all generations fenced by that commit point."""
    state = read_json(state_path, {})
    known = set(state.get('threads', []))
    current = state.get('thread')
    if current:
        known.add(current)
    return current, known


def can_run(task):
    return task['enabled'] and (task['nextRunAt'] is not None or task['schedule']['type'] == 'webhook')


def schedule_fields(task):
    out = {field: task[field] for field in SCHEDULE_FIELDS}
    if 'threadMode' in task:
        out['threadMode'] = task['threadMode']
    return out


def schedule_snapshot(task, observed_at=None):
    return {
        'signature': digest(schedule_fields(task)),
        'next': task['nextRunAt'], 'count': task['runCount'], 'source': task['threadId'],
        'observed_at': observed_at,
    }


def ran_since(task, baseline):
    return (baseline['next'] is not None and task['runCount'] > baseline['count']
            and task['lastRunAt'] is not None
            and timestamp(task['lastRunAt']) >= timestamp(baseline['next']))


def verify_schedules(tasks, sources, target, tracked):
    for task_id, baseline in tracked.items():
        task = tasks.get(task_id)
        if task is None or schedule_snapshot(task)['signature'] != baseline['signature']:
            raise RuntimeError(f'{task_id}: schedule settings changed')
        ran = ran_since(task, baseline)
        if task['threadId'] != target and not (
            ran and task['threadId'] == baseline['source'] and task['nextRunAt'] is None
            and task['schedule']['type'] != 'webhook'
        ):
            raise RuntimeError(f'{task_id}: binding unverified')
        if task['nextRunAt'] != baseline['next'] and not ran:
            raise RuntimeError(f'{task_id}: next run changed without a recorded run')
    if any(task['threadId'] in sources and can_run(task) for task in tasks.values()):
        raise RuntimeError('enabled schedules remain on the outgoing threads')


def schedule_runs(tasks, tracked):
    """Read run references for tasks that fired while being rebound."""
    if not tracked:
        return []
    result = []
    with projection() as db:
        for task_id, baseline in tracked.items():
            task = tasks[task_id]
            source = baseline['source']
            rows = db.execute(
                "SELECT m.run_id,m.thread_id,m.created_at,r.status FROM orchestration_v2_projection_messages m "
                "LEFT JOIN orchestration_v2_projection_runs r USING(run_id) "
                "WHERE m.thread_id IN (?,?) AND m.role='user' AND json_extract(m.payload_json,'$.scheduledTaskId')=? "
                "AND m.created_at>=? ORDER BY m.created_at",
                (source, task['threadId'], task_id, baseline.get('observed_at') or baseline['next'] or '')).fetchall()
            if task.get('lastRunStatus') == 'running':
                raise RuntimeError(f'{task_id}: scheduler receipt pending')
            if rows or task['runCount'] > baseline['count']:
                result.append({'task': task_id, 'last_run_at': task['lastRunAt'], 'run_count': task['runCount'],
                               'runs': [dict(row) for row in rows]})
    return result


def migrate_schedules(attempt, path, sources):
    """Remember the original configuration, and re-read before every write and before publication."""
    target, tracked = attempt['new'], attempt['tasks']
    observed_at = datetime.now(timezone.utc).isoformat(timespec='milliseconds').replace('+00:00', 'Z')
    tasks = schedules()
    remaining = [task for task in tasks.values() if task['threadId'] in sources and can_run(task)]
    for task in remaining:
        tracked.setdefault(task['id'], schedule_snapshot(task, observed_at))
    write_json(path, attempt)
    for initial in remaining:
        task_id = initial['id']
        task = schedules().get(task_id)
        baseline = tracked[task_id]
        if task is None or schedule_snapshot(task)['signature'] != baseline['signature']:
            raise RuntimeError(f'{task_id}: schedule changed before rebind')
        if task['threadId'] == target or not can_run(task):
            continue
        if task['threadId'] != baseline['source']:
            raise RuntimeError(f'{task_id}: binding changed before rebind')
        due = task['nextRunAt']
        if task.get('lastRunStatus') == 'running' or (due and timestamp(due) <= time.time() + 15):
            # Let T3 claim/settle this run before issuing an upsert with its schedule.
            raise RuntimeError(f'{task_id}: due run settling; retry transfer')
        rpc('scheduledTasks.upsert', {**schedule_fields(task), 'threadId': target, 'requireExisting': True})
    verify_schedules(schedules(), sources, target, tracked)
