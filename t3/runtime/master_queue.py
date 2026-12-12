"""T3 queue projection and guarded edits for the Telegram master."""
import sqlite3
import subprocess
from uuid import uuid4

from flow_store import ReceiptUnknown, digest
from rotation_common import RpcNotSent, command_status, current_run, dispatch, projection, timestamp

EDIT = 'queued-run.edit'
MAX_CHARS = 12_000
MAX_MESSAGES = 8
RUN_INPUT = "m.message_id=json_extract(r.payload_json, '$.userMessageId') AND m.thread_id=r.thread_id"


def input_parts(msg):
    return msg.get('batch') or msg.get('album') or [msg]


def private_input(msg, owner):
    chat = msg.get('chat') or {}
    return (chat.get('type') == 'private'
            and not msg.get('guest_query_id')
            and all((part.get('from') or {}).get('id') == owner
                    and not part.get('guest_query_id')
                    and not (part.get('text') or part.get('caption') or '').lstrip().startswith(
                        ('[Приложение ·', '[[confirm'))
                    for part in input_parts(msg)))


def queued_messages(db, thread, *, tail_only=False):
    direction = 'DESC' if tail_only else 'ASC'
    priority = 'ASC' if tail_only else 'DESC'
    limit = 'LIMIT 1' if tail_only else ''
    return db.execute(f"""
        SELECT r.run_id, m.message_id, json_extract(m.payload_json, '$.text') AS text,
               json_array_length(m.payload_json, '$.attachments') AS attachments
        FROM orchestration_v2_projection_runs r
        LEFT JOIN orchestration_v2_projection_messages m ON {RUN_INPUT}
        WHERE r.thread_id=? AND r.status='queued'
        ORDER BY (json_type(m.payload_json, '$.delegatedCompletion') IS NOT NULL) {priority},
                 coalesce(json_extract(r.payload_json, '$.queuePosition'), r.ordinal) {direction},
                 r.ordinal {direction}
        {limit}
    """, (thread,))


def last_queued_message(thread):
    with projection() as db:
        return queued_messages(db, thread, tail_only=True).fetchone()


def moved_input(thread, run_id):
    """Find the original queued run and the current owner of its user message."""
    with projection() as db:
        return db.execute(f"""
            SELECT r.run_id, replacement.run_id, m.message_id,
                   json_extract(replacement.payload_json,'$.userMessageId')=m.message_id AS active_input
            FROM orchestration_v2_projection_runs r
            JOIN orchestration_v2_projection_messages m ON {RUN_INPUT}
            JOIN orchestration_v2_projection_runs replacement
              ON replacement.run_id=m.run_id AND replacement.thread_id=m.thread_id
              AND replacement.run_id!=r.run_id
            WHERE r.thread_id=? AND m.role='user'
              AND r.status='cancelled' AND json_extract(r.payload_json,'$.startedAt') IS NULL
              AND (r.run_id=? OR (replacement.run_id=? AND active_input))
              AND replacement.status IN ('preparing','queued','starting','running','waiting',
                                         'completed','failed','interrupted')
        """, (thread, run_id, run_id)).fetchone()


def edit_status(thread, edit):
    with projection() as db:
        status = command_status(db, thread, edit['command'], EDIT)
        if status == 'rejected':
            return status
        row = db.execute("""
            SELECT r.status, json_extract(m.payload_json,'$.text') AS text
            FROM orchestration_v2_projection_runs r
            JOIN orchestration_v2_projection_messages m ON m.run_id=r.run_id AND m.thread_id=r.thread_id
            WHERE r.thread_id=? AND r.run_id=? AND m.message_id=? AND m.role='user'
        """, (thread, edit['runId'], edit['messageId'])).fetchone()
        if status == 'accepted' and row and edit['marker'] in (row['text'] or ''):
            return 'accepted'
        if status is None and row:
            # The server serializes edits with run start. Once it has started,
            # a still-uncommitted edit can only be rejected.
            if row['status'] != 'queued':
                return 'rejected'
            if digest(row['text']) == edit.get('previous'):
                return 'retry'
        return None


def edit_receipt(thread, edit):
    return {'threadId': thread, 'runId': edit['runId'], 'messageId': edit['messageId'], 'delivery': 'queued'}


def edit_queued(thread, edit, *, retry=False):
    try:
        status = edit_status(thread, edit)
    except sqlite3.Error as error:
        if not retry:
            return None
        raise ReceiptUnknown('queue edit projection unavailable') from error
    if status == 'accepted':
        return edit_receipt(thread, edit)
    if status == 'rejected' or (status is None and not retry):
        return None
    if status != 'retry':
        raise ReceiptUnknown('queue edit awaits a T3 receipt')
    tail = last_queued_message(thread)
    if not tail or tail['run_id'] != edit['runId'] or digest(tail['text']) != edit['previous']:
        if not retry:
            return None
        raise ReceiptUnknown('queue tail changed during edit recovery')
    try:
        dispatch(EDIT, thread, edit['command'], runId=edit['runId'], text=edit['text'])
    except RpcNotSent:
        if not retry:
            return None
    except (RuntimeError, OSError, ValueError, subprocess.SubprocessError):
        pass  # The command receipt, not the socket, says whether it committed.
    try:
        status = edit_status(thread, edit)
    except sqlite3.Error as error:
        raise ReceiptUnknown('queue edit projection unavailable') from error
    if status == 'rejected':
        return None
    if status == 'accepted':
        return edit_receipt(thread, edit)
    raise ReceiptUnknown('queue edit awaits a T3 receipt')


def plan_edit(row, expected, boundary, addition, marker, identity):
    if row['text'] != expected or marker in expected:
        return None
    body = expected[:boundary] + '\n\n' + addition
    text = body + expected[boundary:] + '\n' + marker
    if len(text) > MAX_CHARS:
        return None
    return {'command': str(uuid4()), 'runId': row['run_id'], 'messageId': row['message_id'],
            'previous': digest(expected),
            'text': text, 'boundary': len(body), 'marker': marker, 'identity': identity}


def queue_backlog(thread, pending, replacements, owner, now, threshold):
    """Snapshot the active run and count Telegram inputs behind it."""
    with projection() as db:
        active = db.execute("""
            SELECT r.run_id, json_extract(r.payload_json, '$.startedAt') AS started
            FROM orchestration_v2_projection_runs r
            WHERE r.thread_id=? AND r.status='running'
            ORDER BY r.ordinal DESC LIMIT 1
        """, (thread,)).fetchone()
        if not active or not active['started']:
            return None
        elapsed = now - timestamp(active['started'])
        if elapsed <= threshold:
            return None
        queued = {row[0] for row in db.execute(
            "SELECT run_id FROM orchestration_v2_projection_runs WHERE thread_id=? AND status='queued'", (thread,))}
    count = sum(len(input_parts(item['input'])) for item in pending.values()
                if item.get('stage') == 'accepted' and current_run(item.get('run_id'), replacements) in queued
                and private_input(item.get('input') or {}, owner))
    if not count or any(current_run(item.get('run_id'), replacements) == active['run_id'] and item.get('status')
                        and private_input(item.get('input') or {}, owner) for item in pending.values()):
        return None
    return active['run_id'], int(elapsed // 60), count
