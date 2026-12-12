"""Provenance и транспортные intents в существующем delivery.sqlite; не статусы задач."""
import contextvars
import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

DB = Path(__file__).resolve().parent / '.private/delivery.sqlite'
SOURCE = contextvars.ContextVar('telegram_source', default={})
KEY = contextvars.ContextVar('telegram_request_key', default=None)
SEQUENCE = contextvars.ContextVar('telegram_part_sequence', default=0)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'))


def digest(value):
    return hashlib.sha256(encoded(value).encode()).hexdigest()


def input_identity(bot, msg):
    return f"{bot}:{msg['chat']['id']}:{msg['message_id']}"


def input_marker(identity):
    return '[tochi-input:' + digest(identity) + ']'


@contextmanager
def provenance(source=None, key=None):
    a = SOURCE.set(source or {})
    b = KEY.set(key)
    c = SEQUENCE.set(0)
    try:
        yield
    finally:
        SOURCE.reset(a)
        KEY.reset(b)
        SEQUENCE.reset(c)


class ReceiptUnknown(RuntimeError):
    pass


class FlowStore:
    def __init__(self, path=DB):
        self.path = str(path)
        with self.connect() as db:
            db.executescript('''
            CREATE TABLE IF NOT EXISTS flow_outgoing (
              intent TEXT PRIMARY KEY, fingerprint TEXT NOT NULL, source TEXT NOT NULL,
              method TEXT NOT NULL, state TEXT NOT NULL, result TEXT, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS flow_messages (
              bot TEXT NOT NULL, chat TEXT NOT NULL, message INTEGER NOT NULL,
              revision INTEGER NOT NULL, intent TEXT NOT NULL, source TEXT NOT NULL,
              PRIMARY KEY(bot,chat,message,revision));
            CREATE TABLE IF NOT EXISTS flow_inputs (
              identity TEXT PRIMARY KEY, target TEXT NOT NULL, prompt TEXT NOT NULL,
              state TEXT NOT NULL, receipt TEXT, updated REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS flow_events (
              identity TEXT PRIMARY KEY, payload TEXT NOT NULL, state TEXT NOT NULL, updated REAL NOT NULL);
            ''')
        os.chmod(self.path, 0o600)

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=15)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    def outgoing(self, bot, method, data, files, send, request_key=None):
        source = {'task': None, 'thread': None, 'project': None, 'run': None, 'revision': 0,
                  'single_task': False, 'origin': 'unattributed', **SOURCE.get()}
        file_hashes = {k: hashlib.sha256(Path(v).read_bytes()).hexdigest() for k, v in (files or {}).items()}
        fingerprint = digest({'method': method, 'data': data, 'files': file_hashes})
        intent = digest([bot, request_key or KEY.get() or uuid.uuid4().hex])
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM flow_outgoing WHERE intent=?', (intent,)).fetchone()
            if row:
                if row['source'] != encoded(source) or row['fingerprint'] != fingerprint:
                    raise ValueError('same delivery key with different provenance')
                if row['state'] == 'sent':
                    return {'ok': True, 'result': json.loads(row['result'])}
                if row['state'] != 'rejected':
                    raise ReceiptUnknown('outgoing intent requires reconciliation')
            db.execute('INSERT OR REPLACE INTO flow_outgoing VALUES(?,?,?,?,?,?,?)',
                       (intent, fingerprint, encoded(source), method, 'UNKNOWN', None, time.time()))
        # UNKNOWN is durable before network. A crash or receipt write failure cannot become a resend.
        response = send()
        result = response.get('result')
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if response.get('ok'):
                messages = result if isinstance(result, list) else [result]
                for message in messages:
                    message = message if isinstance(message, dict) else {}
                    mid = message.get('message_id') or data.get('message_id')
                    chat = (message.get('chat') or {}).get('id', data.get('chat_id'))
                    if mid and chat is not None:
                        previous = db.execute('SELECT coalesce(max(revision),0) FROM flow_messages WHERE bot=? AND chat=? AND message=?',
                                              (str(bot), str(chat), mid)).fetchone()[0]
                        db.execute('INSERT INTO flow_messages VALUES(?,?,?,?,?,?)',
                                   (str(bot), str(chat), mid, previous + 1, intent, encoded(source)))
                db.execute('UPDATE flow_outgoing SET state=?,result=?,updated=? WHERE intent=?',
                           ('sent', encoded(result), time.time(), intent))
            else:
                db.execute('UPDATE flow_outgoing SET state=?,updated=? WHERE intent=?',
                           ('rejected', time.time(), intent))
        return response

    def message(self, bot, chat, message):
        with self.connect() as db:
            row = db.execute('SELECT * FROM flow_messages WHERE bot=? AND chat=? AND message=? ORDER BY revision DESC LIMIT 1',
                             (str(bot), str(chat), message)).fetchone()
        return json.loads(row['source']) if row else None

    def input(self, identity, target, prompt):
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            row = db.execute('SELECT * FROM flow_inputs WHERE identity=?', (identity,)).fetchone()
            if row:
                if row['target'] != target or row['prompt'] != prompt:
                    raise ValueError('input identity conflict')
                return dict(row)
            db.execute('INSERT INTO flow_inputs VALUES(?,?,?,?,?,?)',
                       (identity, target, prompt, 'pending', None, time.time()))
        return {'identity': identity, 'target': target, 'prompt': prompt, 'state': 'pending'}

    def claim_input(self, identity):
        with self.connect() as db:
            changed = db.execute("UPDATE flow_inputs SET state='UNKNOWN',updated=? WHERE identity=? AND state='pending'",
                                 (time.time(), identity)).rowcount
        return bool(changed)

    def reset_unsent_input(self, identity):
        with self.connect() as db:
            db.execute("DELETE FROM flow_inputs WHERE identity=? AND state IN ('pending','UNKNOWN')", (identity,))

    def accepted(self, identity, receipt):
        with self.connect() as db:
            db.execute("UPDATE flow_inputs SET state='accepted',receipt=?,updated=? WHERE identity=?",
                       (encoded(receipt), time.time(), identity))
        return self.read_input(identity)

    def read_input(self, identity):
        with self.connect() as db:
            row = db.execute('SELECT * FROM flow_inputs WHERE identity=?', (identity,)).fetchone()
        return dict(row) if row else None

    def event(self, identity, payload):
        with self.connect() as db:
            db.execute('INSERT OR IGNORE INTO flow_events VALUES(?,?,?,?)',
                       (identity, encoded(payload), 'pending', time.time()))
            row = db.execute('SELECT * FROM flow_events WHERE identity=?', (identity,)).fetchone()
        return dict(row)

    def finish_event(self, identity):
        with self.connect() as db:
            db.execute("UPDATE flow_events SET state='saved',updated=? WHERE identity=?", (time.time(), identity))
