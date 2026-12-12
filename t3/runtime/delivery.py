"""Приватная очередь доставки итогов T3; один ключ на конкретный runId."""
import json
import os
import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

DEFAULT_DB = Path(__file__).resolve().parent / '.private/delivery.sqlite'
RECEIPT_UNKNOWN_TTL = 3 * 86400


def tochi_app_enabled():
    """Флаг tochi_app_enabled в config.json; по умолчанию False (tochi-app отключён)."""
    try:
        import tglib
        return bool(tglib.CONFIG.get('tochi_app_enabled', False))
    except Exception:
        return False


class Outbox:
    def __init__(self, path=DEFAULT_DB):
        self.path = str(path)
        with self.connect() as db:
            db.executescript('''
                CREATE TABLE IF NOT EXISTS compensated_runs (
                    run_id TEXT PRIMARY KEY, replacement_run_id TEXT UNIQUE
                );
                CREATE TABLE IF NOT EXISTS rotation_fences (run_id TEXT PRIMARY KEY);
                CREATE TABLE IF NOT EXISTS routes (run_id TEXT PRIMARY KEY, message TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS deliveries (
                    run_id TEXT PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL,
                    ready_at REAL NOT NULL, lease_until REAL NOT NULL DEFAULT 0,
                    cursor INTEGER NOT NULL DEFAULT 0, attempts INTEGER NOT NULL DEFAULT 0,
                    last_error TEXT, updated REAL NOT NULL
                );
            ''')
            if 'first_error' not in {r[1] for r in db.execute('PRAGMA table_info(deliveries)')}:
                db.execute('ALTER TABLE deliveries ADD COLUMN first_error REAL')  # когда доставка упала впервые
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

    def sent_run_ids(self):
        with self.connect() as db:
            return {row[0] for row in db.execute("""
                WITH RECURSIVE sent(run_id) AS (
                    SELECT d.run_id FROM deliveries d WHERE status IN ('sent','fallback_sent')
                    AND NOT EXISTS (SELECT 1 FROM compensated_runs c WHERE c.run_id=d.run_id)
                    UNION
                    SELECT c.run_id FROM compensated_runs c JOIN sent s ON s.run_id=c.replacement_run_id
                ) SELECT run_id FROM sent
            """)}

    def is_sent(self, run_id):
        with self.connect() as db:
            return db.execute("""
                WITH RECURSIVE chain(run_id) AS (
                    SELECT ?
                    UNION
                    SELECT c.replacement_run_id FROM compensated_runs c JOIN chain r USING (run_id)
                    WHERE c.replacement_run_id IS NOT NULL
                ) SELECT 1 FROM deliveries d JOIN chain USING (run_id)
                WHERE status IN ('sent','fallback_sent')
                AND NOT EXISTS (SELECT 1 FROM compensated_runs c WHERE c.run_id=d.run_id) LIMIT 1
            """, (run_id,)).fetchone() is not None

    def replacement_runs(self):
        with self.connect() as db:
            return dict(db.execute('SELECT run_id,replacement_run_id FROM compensated_runs '
                                   'WHERE replacement_run_id IS NOT NULL'))

    @staticmethod
    def has_flow_inputs(db):
        return db.execute("SELECT 1 FROM sqlite_master WHERE name='flow_inputs' AND type='table'").fetchone() is not None

    def flow_prompt(self, run_id):
        with self.connect() as db:
            if self.has_flow_inputs(db):
                row = db.execute(
                    "SELECT prompt FROM flow_inputs WHERE state='accepted' AND json_extract(receipt,'$.runId')=?",
                    (run_id,)).fetchone()
                return row[0] if row else None
        return None

    def register_replay(self, old_run, new_run, msg, *, target=None, message_id=None, moved=False):
        with self.connect() as db:
            if moved:
                # T3 already moved the input. Fence the old final and copy its route
                # in one transaction, including when the notifier has claimed it.
                self._confirm_cancellation(db, old_run)
                db.execute("UPDATE compensated_runs SET replacement_run_id=NULL "
                           "WHERE replacement_run_id=? AND run_id!=?", (new_run, old_run))
            changed = db.execute(
                "UPDATE compensated_runs SET replacement_run_id=? WHERE run_id=? "
                "AND (replacement_run_id IS NULL OR replacement_run_id=?)", (new_run, old_run, new_run)
            ).rowcount
            if not changed:
                raise ValueError('replacement conflicts with compensation record')
            self._insert_route(db, new_run, msg, replace=moved)
            if target and self.has_flow_inputs(db):
                receipt = json.dumps({'threadId': target, 'messageId': message_id,
                                      'runId': new_run, 'delivery': 'reconciled'})
                db.execute(
                    "UPDATE flow_inputs SET target=?,receipt=?,updated=? "
                    "WHERE state='accepted' AND json_extract(receipt,'$.runId')=?",
                    (target, receipt, time.time(), old_run))

    def suppress_cancelled(self, run_id):
        """Fence late finals only if no final could already have reached Telegram."""
        if not self.reserve_cancellation(run_id):
            return False
        self.confirm_cancellation(run_id)
        return True

    def reserve_cancellation(self, run_id):
        """Pause delivery while rotation tries to cancel an unstarted turn."""
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if db.execute('SELECT 1 FROM compensated_runs WHERE run_id=?', (run_id,)).fetchone():
                return True
            row = db.execute('SELECT status, attempts, cursor FROM deliveries WHERE run_id=?', (run_id,)).fetchone()
            if row and (row['status'] != 'pending' or row['attempts'] or row['cursor']):
                return False
            db.execute('INSERT OR IGNORE INTO rotation_fences VALUES (?)', (run_id,))
            return True

    def release_cancellation(self, run_id):
        with self.connect() as db:
            db.execute('DELETE FROM rotation_fences WHERE run_id=?', (run_id,))

    def confirm_cancellation(self, run_id):
        """Called after T3 proves our cancellation committed before the turn started."""
        with self.connect() as db:
            self._confirm_cancellation(db, run_id)

    @staticmethod
    def _confirm_cancellation(db, run_id):
        db.execute('INSERT OR IGNORE INTO compensated_runs(run_id) VALUES (?)', (run_id,))
        db.execute("UPDATE deliveries SET status='dropped' WHERE run_id=? AND status='pending'", (run_id,))
        db.execute('DELETE FROM rotation_fences WHERE run_id=?', (run_id,))

    @staticmethod
    def _insert_route(db, run_id, msg, *, replace=False):
        route = {k: v for k, v in msg.items() if k not in ('batch', 'album')}
        conflict = 'DO UPDATE SET message=excluded.message' if replace else 'DO NOTHING'
        db.execute('INSERT INTO routes VALUES(?,?) ON CONFLICT(run_id) ' + conflict,
                   (run_id, json.dumps(route)))

    def register_route(self, run_id, msg):
        with self.connect() as db:
            self._insert_route(db, run_id, msg)

    def route(self, run_id):
        with self.connect() as db:
            row = db.execute('SELECT message FROM routes WHERE run_id=?', (run_id,)).fetchone()
        return json.loads(row[0]) if row else None

    def reserve_queue_alert(self, run_id):
        """Share the progress key with the notifier before sending a watchdog alert."""
        key = f'progress:{run_id}'
        payload = json.dumps({'runId': key, 'kind': 'queue_alert', 'deliveries': []})
        now = time.time()
        with self.connect() as db:
            # A reservation is never a delivery job. Unknown Telegram outcomes
            # retain it and block both a duplicate alert and ordinary progress.
            return db.execute(
                "INSERT OR IGNORE INTO deliveries(run_id,payload,status,ready_at,updated) VALUES(?,?,'dropped',?,?)",
                (key, payload, now, now)).rowcount != 0

    def release_queue_alert(self, run_id):
        with self.connect() as db:
            db.execute("DELETE FROM deliveries WHERE run_id=? AND status='dropped' "
                       "AND json_extract(payload,'$.kind')='queue_alert'", (f'progress:{run_id}',))

    def enqueue(self, event, delay=8, replace_pending=False):
        now = time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            if any(db.execute('SELECT 1 FROM compensated_runs WHERE run_id=?', (origin,)).fetchone()
                   for origin in (event['runId'], event.get('originRunId'), event.get('completionOriginRunId'))
                   if origin):
                return
            db.execute('INSERT OR IGNORE INTO deliveries(run_id,payload,status,ready_at,updated) VALUES(?,?,?,?,?)',
                       (event['runId'], json.dumps(event, ensure_ascii=False), 'pending', now + delay, now))
            if replace_pending:
                db.execute("UPDATE deliveries SET payload=?,ready_at=?,updated=? WHERE run_id=? AND status='pending' AND cursor=0 AND lease_until<?",
                           (json.dumps(event, ensure_ascii=False), now + delay, now, event['runId'], now))

    def claim(self, run_id=None):
        now = time.time()
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            where = """status IN ('pending','sending') AND lease_until<? AND NOT EXISTS (
                SELECT 1 FROM (SELECT run_id FROM compensated_runs UNION ALL SELECT run_id FROM rotation_fences)
                AS blocked WHERE blocked.run_id IN (
                    deliveries.run_id, json_extract(deliveries.payload, '$.originRunId'),
                    json_extract(deliveries.payload, '$.completionOriginRunId')))"""
            args = [now]
            if run_id is None:
                where += ' AND ready_at<=?'
                args.append(now)
            else:
                where += ' AND run_id=?'
                args.append(run_id)
            row = db.execute('SELECT * FROM deliveries WHERE ' + where + ' ORDER BY ready_at LIMIT 1', args).fetchone()
            if row is None:
                return None
            db.execute("UPDATE deliveries SET status='sending',lease_until=?,attempts=attempts+1,updated=? WHERE run_id=?",
                       (now + 180, now, row['run_id']))
            return dict(row)

    def advance(self, run_id, cursor):
        with self.connect() as db:
            db.execute('UPDATE deliveries SET cursor=?,lease_until=?,updated=? WHERE run_id=?',
                       (cursor, time.time() + 180, time.time(), run_id))

    def sent(self, run_id):
        with self.connect() as db:
            db.execute("UPDATE deliveries SET status='sent',lease_until=0,last_error=NULL,updated=? WHERE run_id=?",
                       (time.time(), run_id))

    def retry(self, run_id, error):
        with self.connect() as db:
            row = db.execute('SELECT attempts FROM deliveries WHERE run_id=?', (run_id,)).fetchone()
            delay = min(300, 5 * 2 ** min(row['attempts'] if row else 1, 6))
            db.execute("UPDATE deliveries SET status='pending',lease_until=0,ready_at=?,last_error=?,updated=?,"
                       "first_error=COALESCE(first_error,?) WHERE run_id=?",
                       (time.time() + delay, type(error).__name__, time.time(), time.time(), run_id))

    def expired(self, max_age):
        """Записи, которые не доставляются дольше max_age секунд (потолок повторов)."""
        now = time.time()
        with self.connect() as db:
            rows = db.execute("SELECT * FROM deliveries WHERE status='pending' AND first_error IS NOT NULL "
                              "AND first_error<? AND lease_until<?", (now - max_age, now)).fetchall()
        return [dict(row) for row in rows]

    def close(self, run_id, status, *, expected='pending'):
        with self.connect() as db:
            db.execute("UPDATE deliveries SET status=?,lease_until=0,updated=? WHERE run_id=? AND status=?",
                       (status, time.time(), run_id, expected))

    def postpone(self, run_id, seconds=60):
        with self.connect() as db:
            db.execute('UPDATE deliveries SET ready_at=?,updated=? WHERE run_id=?', (time.time() + seconds, time.time(), run_id))

    def prune_receipt_unknown(self, max_age=RECEIPT_UNKNOWN_TTL, now=None):
        """Переводит устаревшие manual_review/receipt_unknown старше max_age в dropped.
        Строка с run_id остаётся (защита от повторной доставки), свежие записи не трогаем."""
        now = time.time() if now is None else now
        cutoff = now - max_age
        with self.connect() as db:
            db.execute('BEGIN IMMEDIATE')
            cur = db.execute(
                "UPDATE deliveries SET status='dropped',lease_until=0,updated=? "
                "WHERE status='manual_review' AND last_error='receipt_unknown' AND updated<?",
                (now, cutoff))
            return cur.rowcount

    def dispatch(self, send, default_plan, run_id=None, *, should_deliver=None):
        from flow_store import ReceiptUnknown, provenance

        row = self.claim(run_id)
        if row is None:
            return False
        run_id = row['run_id']
        try:
            event = json.loads(row['payload'])
            planned_route = event.get('routeSourceRunId')
            if should_deliver is not None and not should_deliver(event):
                self.close(run_id, 'dropped', expected='sending')
                return True
            changed_route = planned_route != event.get('routeSourceRunId')
            if changed_route and (row['cursor'] or (row['status'] == 'sending' and 'deliveries' in event)):
                raise ReceiptUnknown('Telegram route changed while delivery may have reached Telegram')
            if changed_route or 'deliveries' not in event or event.get('requestId'):
                event['deliveries'] = default_plan(event)
                with self.connect() as db:
                    db.execute('UPDATE deliveries SET payload=? WHERE run_id=?',
                               (json.dumps(event, ensure_ascii=False), run_id))
            # Сохраняем неизменный план ДО API: bridge и фоновая доставка возобновляют
            # одинаковые edit/send части с одинаковыми адресатами и границами текста.
            for index, part in enumerate(event['deliveries'][row['cursor']:], row['cursor']):
                source = event.get('provenance') or {'thread': event.get('threadId'),
                         'run': event.get('originRunId', run_id), 'single_task': False}
                with provenance(source, run_id + ':' + str(index)):
                    result = send(part['method'], part['data'])
                if run_id.startswith('progress:') and isinstance(result, dict) and result.get('message_id'):
                    part['receipt'] = {'message_id': result['message_id'],
                                       'chat_id': (result.get('chat') or {}).get('id')}
                    with self.connect() as db:
                        db.execute('UPDATE deliveries SET payload=? WHERE run_id=?',
                                   (json.dumps(event, ensure_ascii=False), run_id))
                self.advance(run_id, index + 1)
            self.sent(run_id)
            # Telegram receipt is final; an unavailable app must never retry that delivery.
            if tochi_app_enabled():
                try:
                    import tgsend_app
                    tgsend_app.mirror_final(event, self.route(run_id))
                except Exception as error:
                    print(f'warn: final app mirror: {type(error).__name__}', flush=True)
            return True
        except Exception as error:
            if isinstance(error, ReceiptUnknown):
                with self.connect() as db:
                    db.execute("UPDATE deliveries SET status='manual_review',lease_until=0,last_error=?,updated=? WHERE run_id=?",
                               ('receipt_unknown', time.time(), run_id))
            else:
                self.retry(run_id, error)
            raise
