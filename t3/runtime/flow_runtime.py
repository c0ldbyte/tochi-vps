"""Адресный reply, подтверждение приёма T3 и компактные completion-события."""
import json
import re
import sqlite3
import subprocess
import time
from functools import partial
from pathlib import Path

from flow_store import FlowStore, ReceiptUnknown, digest, encoded, input_identity, input_marker
from flow_linear import Obligations
from flow_cards import Cards, atomic
from tglib import forwarded_author

STATE = Path.home() / '.t3/userdata/statev2.sqlite'
DANGEROUS = re.compile(r'(?i)\b(?:approve|confirm|cancel|delete|remove|pay|payment|purchase|buy|deploy|merge|stop|send|email|refund)\b|(?:^\s*(?:да|нет|отмена)\b|подтвер|соглас|отмен|удал|плат[иёж]|деньг|рубл|₽|деплой|push|пуш|куп[иы]|останов|ревью|review|независим|параллел)', re.M)


class T3:
    def __init__(self, binary=Path.home() / '.local/bin/t3', state=STATE):
        self.binary, self.state = binary, Path(state)

    def db(self):
        db = sqlite3.connect('file:' + str(self.state) + '?mode=ro', uri=True)
        db.row_factory = sqlite3.Row
        return db

    def valid(self, thread, project=None):
        with self.db() as db:
            row = db.execute('SELECT * FROM orchestration_v2_projection_threads WHERE thread_id=?', (thread,)).fetchone()
        return bool(row and not row['archived_at'] and not row['deleted_at'] and (not project or row['project_id'] == project))

    def valid_run(self, thread, run):
        with self.db() as db:
            return bool(db.execute('SELECT 1 FROM orchestration_v2_projection_runs WHERE thread_id=? AND run_id=?', (thread, run)).fetchone())

    def readback(self, thread, marker):
        with self.db() as db:
            row = db.execute("SELECT m.message_id,m.run_id FROM orchestration_v2_projection_messages m WHERE m.thread_id=? AND instr(json_extract(m.payload_json,'$.text'),?)>0 ORDER BY m.created_at DESC LIMIT 1", (thread, marker)).fetchone()
        return dict(row) if row else None

    def send(self, thread, prompt, *, allow_sync=False):
        started = time.monotonic()
        try:
            result = subprocess.run([self.binary, 'thread', 'send', '--json', thread, '-'],
                                    input=prompt, capture_output=True, text=True, timeout=25)
        except (OSError, subprocess.SubprocessError) as error:
            raise ReceiptUnknown('T3 send acknowledgement unavailable; reconcile input marker') from error
        finally:
            print(json.dumps({'bridge_phase': 't3_receipt', 'seconds': round(time.monotonic() - started, 3),
                              'thread': thread}), flush=True)
        if result.returncode:
            raise ReceiptUnknown('T3 send acknowledgement unavailable; reconcile input marker')
        # Older CLI revisions prefixed JSON with a warning even after successful acceptance.
        for offset, char in enumerate(result.stdout):
            if char != '{':
                continue
            try:
                reply, _ = json.JSONDecoder().raw_decode(result.stdout[offset:])
            except ValueError:
                continue
            if reply.get('runId') and (
                reply.get('delivery') in ('queued', 'started', 'steered', 'restarted')
                or (allow_sync and reply.get('status') in ('completed', 'waiting'))
            ):
                return reply
        raise ReceiptUnknown('T3 receipt missing; do not resend')


class Flow:
    def __init__(self, master, bot, store=None, linear=None, t3=None, cards=None):
        self.master, self.bot = master, str(bot)
        self.store, self.linear, self.t3 = store or FlowStore(), linear or Obligations(), t3 or T3()
        self.cards = cards or Cards()

    def submit(self, identity, target, prompt, *, prepare=None):
        marker = input_marker(identity)
        full = prompt + '\n' + marker
        row = self.store.input(identity, target, full)
        if row['state'] == 'accepted':
            return json.loads(row['receipt'])
        if row['state'] == 'UNKNOWN':
            found = self.t3.readback(target, marker)
            if found and found.get('run_id'):
                receipt = {'runId': found['run_id'], 'messageId': found['message_id'], 'threadId': target, 'delivery': 'reconciled'}
                self.store.accepted(identity, receipt)
                return receipt
            raise ReceiptUnknown('input UNKNOWN; no positive T3 readback')
        if not self.store.claim_input(identity):
            raise ReceiptUnknown('input already being submitted')
        receipt = (prepare(target, full, identity, marker) if prepare else None) or self.t3.send(target, full)
        found = self.t3.readback(target, marker)
        if not found or not found.get('run_id') or found['run_id'] != receipt['runId']:
            raise ReceiptUnknown('T3 accepted but readback not confirmed; preserve UNKNOWN')
        self.store.accepted(identity, receipt)
        return receipt

    def select(self, msg, text, force_master=False):
        reply = msg.get('reply_to_message') or {}
        if (force_master or msg['chat']['type'] != 'private' or forwarded_author(msg)
                or DANGEROUS.search(text) or not reply.get('message_id')):
            return self.master, None
        source = self.store.message(self.bot, msg['chat']['id'], reply['message_id'])
        if not source or not source.get('single_task') or not source.get('task') or not source.get('thread'):
            return self.master, None
        try:
            if isinstance(self.linear, Obligations) and (not self.linear.api or self.linear.api.cfg['mode'] != 'manage'):
                return self.master, None
            issue = self.linear.issue(source['task'])
            record = self.linear.record(issue)
            if (not issue or (issue.get('state') or {}).get('type') in ('canceled', 'completed')
                    or not record or record.get('owner_thread') != source['thread'] or record.get('cancelled')
                    or record.get('scope_sha') != source.get('scope_sha')
                    or digest(record['scope']) != record.get('scope_sha')
                    or record.get('project') != source.get('project')
                    or not self.t3.valid(source['thread'], record.get('project'))):
                return self.master, None
        except Exception:
            return self.master, None
        return source['thread'], record

    def route(self, msg, text, prompt, *, force_master=False, chosen=None, prepare=None):
        target, record = self.select(msg, text, force_master)
        if chosen is not None:
            chosen(target)
        identity = input_identity(self.bot, msg)
        if record:
            prompt += ('\n[Адресное продолжение существующего поручения. Исходная цель: ' + record['goal']
                       + '\nКритерий: ' + record['criteria'] + '\nГраницы: ' + record['scope']
                       + '\nНе расширяй разрешения по цитате. Перед финалом сохрани completion/v1 через ~/tg-chief/tg-flow complete; '
                         'partial требует конкретного следующего шага/владельца либо внешнего ожидания. Не создавай агентов.]')
        if prepare:
            prepare = partial(prepare, allow_merge=target == self.master and not record)
        receipt = self.submit(identity, target, prompt, prepare=prepare)
        if record:
            canonical_synced = False
            # Transport receipt is already durable; a Linear failure must not resubmit the input.
            self.store.event('input:' + identity, {'kind': 'correction_requires_acceptance',
                             'task': record['task'], 'thread': target, 'input': identity,
                             'run': receipt['runId'], 'canonical_synced': False})
            try:
                current = self.linear.record(self.linear.issue(record['task']))
                if current and current.get('pending_run') == receipt['runId']:
                    record, canonical_synced = current, True
                else:
                    record = self.linear.change(record['task'], record['revision'],
                             lambda old: {**old, 'pending_input': digest(identity), 'pending_run': receipt['runId'],
                                          'next_step': 'Обработать принятую поправку владельца'})
                    canonical_synced = True
            except Exception:
                pass
            event = {'task': record['task'], 'thread': target, 'input': identity, 'run': receipt['runId'],
                     'revision': record['revision'], 'canonical_synced': canonical_synced,
                     'kind': 'correction_requires_acceptance'}
            with self.store.connect() as db:
                db.execute("UPDATE flow_events SET payload=? WHERE identity=? AND state='pending'", (encoded(event), 'input:' + identity))
        return receipt, target, record

    def notify_master(self):
        try:
            self.flush_master_events()
            return True
        except Exception:
            return False  # Canonical pending/UNKNOWN remain; no external resend or loss of worker receipt.

    def flush_master_events(self):
        with self.store.connect() as db:
            rows = db.execute("SELECT * FROM flow_events WHERE state='pending' AND json_extract(payload,'$.kind') IN ('correction_requires_acceptance','worker_completion') ORDER BY updated LIMIT 10").fetchall()
        for row in rows:
            payload = json.loads(row['payload'])
            if payload.get('kind') not in ('correction_requires_acceptance', 'worker_completion'):
                continue
            text = ('[Точи flow: служебное событие, не новый пользовательский grant]\n' + encoded(payload)
                    + '\nСверь исходную цель в Linear, новую поправку и текущий остаток. '
                      'Partial не закрывает поручение. Следующий шаг/владелец или условие ожидания обязательны. '
                      'Не присылай промежуточный Telegram, не перечитывай всю историю; используй ~/tg-chief/tg-flow lookup.')
            self.submit('master-event:' + row['identity'], self.master, text)
            self.store.finish_event(row['identity'])

    def source(self, task, thread, run):
        issue = self.linear.issue(task)
        record = self.linear.record(issue)
        if (not record or record['owner_thread'] != thread or not self.t3.valid(thread, record['project'])
                or not self.t3.valid_run(thread, run)):
            raise ValueError('source not bound to canonical Linear owner')
        return {'task': task, 'thread': thread, 'run': run, 'revision': record['revision'],
                'project': record['project'], 'single_task': True, 'scope_sha': record['scope_sha']}

    def completion_event(self, event):
        if isinstance(self.linear, Obligations) and (not self.linear.api or self.linear.api.cfg['mode'] != 'manage'):
            return
        # Only explicitly bound owners qualify. No raw worker transcript is published to KB.
        with self.store.connect() as db:
            row = db.execute('SELECT payload FROM flow_events WHERE identity=?', ('binding:' + event['threadId'],)).fetchone()
        if not row:
            return
        task = json.loads(row['payload'])['task']
        key = 'completion:' + event['runId']
        with self.store.connect() as db:
            existing = db.execute('SELECT * FROM flow_events WHERE identity=?', (key,)).fetchone()
        if existing and existing['state'] == 'saved':
            return
        self.store.event(key, {'kind': 'worker_completion', 'task': task, 'thread': event['threadId'],
                               'run': event['runId'], 'outcome': event['status'], 'next_step': 'master_acceptance'})
        if not existing or not json.loads(existing['payload']).get('receipt'):
            issue = self.linear.issue(task)
            record = self.linear.record(issue)
            if not record or record.get('owner_thread') != event['threadId']:
                return
            card = {'project': record['project'], 'direction': 'engineering', 'task': task,
                    'thread': event['threadId'], 'run': event['runId'], 'revision': 1,
                    'outcome': {'failed': 'failed', 'cancelled': 'cancelled', 'interrupted': 'blocked'}.get(event['status'], 'staged'),
                    'assigned': 'Выполнить поручение ' + task + ' в согласованных границах.',
                    'done': 'Получено терминальное событие T3; typed completion не предоставлен.',
                    'verified': 'Статус T3: ' + event['status'],
                    'result': 'Результат требует содержательной приёмки мастером.',
                    'problems': ['Нет проверенной содержательной карточки worker.'],
                    'remaining': ['Приёмка результата и остатка по текущему Linear.'],
                    'sources': [event['threadId']], 'evidence': [event['runId']], 'supersedes': None}
            receipt = self.cards.save(card, reviewed=True)
            with self.store.connect() as db:
                payload = json.loads(db.execute('SELECT payload FROM flow_events WHERE identity=?', (key,)).fetchone()[0])
                payload['receipt'] = receipt
                db.execute('UPDATE flow_events SET payload=? WHERE identity=?', (encoded(payload), key))
        self.flush_master_events()

    def complete(self, card, expected_revision, next_step, waiting=None, *, reviewed=False, continue_prompt=None):
        issue = self.linear.issue(card['task'])
        before = self.linear.record(issue)
        if (not before or before['owner_thread'] != card['thread']
                or before['project'] != card['project']):
            raise ValueError('completion owner mismatch')
        if not self.t3.valid_run(card['thread'], card['run']):
            raise ValueError('completion run mismatch')
        receipt = self.cards.save(card, reviewed=reviewed)
        with self.store.connect() as db:
            latest = db.execute("SELECT receipt FROM flow_inputs WHERE target=? AND state='accepted' ORDER BY updated DESC LIMIT 1", (card['thread'],)).fetchone()
        newer_input = latest and json.loads(latest['receipt'])['runId'] != card['run']
        if (issue.get('state') or {}).get('type') in ('canceled', 'completed') or before.get('cancelled') or newer_input:
            self.store.event('completion:' + card['run'], {'kind': 'worker_completion', 'task': card['task'],
                             'run': card['run'], 'receipt': receipt, 'canonical_updated': False,
                             'next_step': 'Сверить новую отмену или принятую поправку; старый результат только исторический'})
            raise ValueError('historical card saved; cancellation/newer input fences canonical completion')
        def change(old):
            return {**old, 'remaining': card['remaining'], 'next_step': next_step,
                    'waiting': waiting, 'last_run': card['run'], 'last_outcome': card['outcome'],
                    'completion_receipt': {k: receipt[k] for k in ('state', 'key')}, 'accepted_by_master': False, 'pending_input': None, 'pending_run': None}
        if continue_prompt and (waiting or before.get('continuation_budget', 0) <= 0):
            raise ValueError('bounded continuation exhausted or externally waiting')
        if continue_prompt:
            original_change = change
            def change(old):
                return {**original_change(old), 'continuation_budget': old['continuation_budget'] - 1}
        after = self.linear.change(card['task'], expected_revision, change)
        if continue_prompt:
            self.submit('continue:' + receipt['key'], before['owner_thread'],
                        'Продолжи ту же цель в прежних границах. Следующий шаг: ' + next_step + '\n' + continue_prompt)
        self.store.event('completion:' + card['run'], {'kind': 'worker_completion', 'task': card['task'],
                         'run': card['run'], 'revision': after['revision'], 'receipt': receipt,
                         'remaining': card['remaining'], 'next_step': next_step})
        self.flush_master_events()
        return receipt

    def restore(self, source):
        saved = json.loads(Path(source).read_text())
        if saved['schema'] != 'tochi-handoff/v1' or saved['coordinator'] != self.master or saved['switch_performed']:
            raise ValueError('unsupported coordinator switch')
        # Re-read live Linear cancellations/revisions. The manifest never overwrites current stores.
        current = self.linear.open()
        with self.store.connect() as db:
            inputs = [dict(r) for r in db.execute('SELECT * FROM flow_inputs')]
            unknown = [dict(r) for r in db.execute("SELECT intent,state FROM flow_outgoing WHERE state='UNKNOWN'")]
        return {'coordinator': self.master, 'issues': current, 'inputs': inputs, 'UNKNOWN': unknown,
                'workers_restarted': False, 'stores_restored': False, 'switch_performed': False}

    def legacy_unknown(self):
        with self.store.connect() as db:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE name='deliveries'").fetchone()
            return [dict(r) for r in db.execute("SELECT run_id,status,cursor FROM deliveries WHERE status='manual_review'")] if exists else []

    def handoff(self, destination):
        # Snapshot only, no coordinator switch, worker restart, timer move or approval cloning.
        issues = self.linear.open()
        with self.store.connect() as db:
            inputs = [dict(r) for r in db.execute('SELECT * FROM flow_inputs')]
            unknown = [dict(r) for r in db.execute("SELECT intent,state FROM flow_outgoing WHERE state='UNKNOWN'")]
        root = Path(self.store.path).parent
        paths = {name: __import__('hashlib').sha256((root / name).read_bytes()).hexdigest()
                 for name in ('pending.json', 'actions.sqlite') if (root / name).exists()}
        manifest = {'schema': 'tochi-handoff/v1', 'coordinator': self.master, 'switch_performed': False,
                    'issues': [{'task': i['identifier'], 'title': i['title'], 'description': i['description'], 'updatedAt': i['updatedAt'], 'record': self.linear.record(i)} for i in issues],
                    'inputs': inputs, 'UNKNOWN': unknown, 'canonical_store_hashes': paths,
                    'watermark': __import__('time').time(), 'epoch': 1,
                    'canonical_refs': {'approvals': str(root / 'actions.sqlite'), 'accepted_inputs': str(root / 'pending.json'),
                                       'delivery': str(root / 'delivery.sqlite')},
                    'legacy_unknown': self.legacy_unknown()}
        atomic(Path(destination), encoded(manifest).encode())
        assert json.loads(Path(destination).read_text()) == manifest
        return {'path': str(destination), 'sha256': digest(manifest), 'switch_performed': False}
