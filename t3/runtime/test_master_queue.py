import test_support  # Install offline boundaries.
import json
import sqlite3
import threading
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import bridge
import master_queue
import notify
import rotation_common
import tglib
import watchdog
from delivery import Outbox
from flow_runtime import Flow, T3
from flow_store import FlowStore, digest

OWNER = tglib.OWNER_ID
MASTER = 'test-master'


def message(mid, text='Продолжение', **extra):
    return {'message_id': mid, 'text': text, 'chat': {'id': OWNER, 'type': 'private'},
            'from': {'id': OWNER}, **extra}


class QueueTests(unittest.TestCase):
    def setUp(self):
        root = self.enterContext(TemporaryDirectory())
        self.root = Path(root)
        self.path = self.root / 't3.sqlite'
        self.box = Outbox(self.root / 'delivery.sqlite')
        self.flow_store = FlowStore(self.box.path)
        self.transport = T3(state=self.path)
        self.transport.send = Mock(side_effect=self.send)
        self.flow = Flow(MASTER, bridge.BOT['id'], store=self.flow_store, t3=self.transport,
                         linear=Mock(), cards=Mock())
        self.config = self.root / 'config.json'
        self.config.write_text(json.dumps({'master_thread': MASTER, 'queue_alert_after_sec': 300}))
        self.enterContext(patch.multiple(rotation_common, CONFIG=self.config, T3_DB=self.path))
        self.enterContext(patch.multiple(bridge, PENDING_FILE=self.root / 'pending.json',
                                         ROUTE_LOCK=self.root / 'route.lock', Outbox=lambda: self.box,
                                         FlowStore=lambda: self.flow_store, active_workers=set(), PROGRESS_AFTER=0))
        self.enterContext(patch.object(watchdog, 'CONFIG', self.config))
        self.enterContext(patch.dict(tglib.CONFIG, flow_enabled=True, flow_frozen=True, queue_merge=True,
                                     compact_prompt=['style']))
        self.enterContext(patch('flow_runtime.Flow', return_value=self.flow))
        self.edit = self.enterContext(patch.object(master_queue, 'dispatch', side_effect=self.edit_run))
        self.with_db('''
            CREATE TABLE orchestration_v2_projection_runs (
                run_id TEXT, thread_id TEXT, ordinal INT, status TEXT, payload_json TEXT
            );
            CREATE TABLE orchestration_v2_projection_messages (
                message_id TEXT, thread_id TEXT, run_id TEXT, role TEXT, created_at TEXT, payload_json TEXT
            );
            CREATE TABLE orchestration_command_receipts (
                command_id TEXT, aggregate_kind TEXT, aggregate_id TEXT, status TEXT, command_type TEXT
            );
        ''')

    def with_db(self, script):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.executescript(script)

    def send(self, thread, prompt):
        number = self.transport.send.call_count
        run_id, message_id = f'run-{number}', f'msg-{number}'
        status = 'running' if number == 1 else 'queued'
        run_payload = json.dumps({'userMessageId': message_id, 'startedAt':
                                  '1970-01-01T00:00:01Z' if status == 'running' else None})
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("INSERT INTO orchestration_v2_projection_runs VALUES(?,?,?,?,?)",
                       (run_id, thread, number, status, run_payload))
            db.execute("INSERT INTO orchestration_v2_projection_messages VALUES(?,?,?,?,?,?)",
                       (message_id, thread, run_id, 'user', '1970', json.dumps({'text': prompt})))
        return {'runId': run_id, 'messageId': message_id, 'delivery': 'queued'}

    def edit_run(self, kind, thread, key, *, runId, text):
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = db.execute("""
                UPDATE orchestration_v2_projection_messages SET payload_json=json_set(payload_json,'$.text',?)
                WHERE run_id=? AND EXISTS (SELECT 1 FROM orchestration_v2_projection_runs
                                            WHERE run_id=? AND status='queued')
            """, (text, runId, runId)).rowcount
            db.execute("INSERT INTO orchestration_command_receipts VALUES(?,'thread',?,?,?)",
                       (key, thread, 'accepted' if changed else 'rejected', kind))
        if not changed:
            raise RuntimeError('command rejected')

    def key(self, mid):
        return f'{OWNER}:{mid}'

    def check_moved_input(self, msg, method, address, *, final_first=False, cursor=0):
        self.submit(1)
        receipt = self.transport.send(MASTER, '[Telegram · payload]')
        old_run, new_run = receipt['runId'], 'run-1'
        self.box.register_route(old_run, msg)
        cancel = {'runId': old_run, 'threadId': MASTER, 'input': 'telegram',
                  'status': 'cancelled', 'text': 'Обработка этого запроса остановлена.'}
        self.with_db("UPDATE orchestration_v2_projection_runs SET status='cancelled' WHERE run_id='run-2'")
        self.assertIsNone(master_queue.moved_input(MASTER, old_run))
        if not final_first:
            cancel['deliveries'] = bridge.delivery_plan(msg, cancel['text'])
        self.box.enqueue(cancel, delay=8 if final_first else 0)
        self.with_db("""
            UPDATE orchestration_v2_projection_runs SET
                payload_json=json_set(payload_json,'$.userMessageId','msg-2'), status='queued'
            WHERE run_id='run-1';
            UPDATE orchestration_v2_projection_messages SET run_id='run-1' WHERE message_id='msg-2';
        """)
        self.assertIsNotNone(master_queue.moved_input(MASTER, old_run))
        final = {'runId': new_run, 'threadId': MASTER, 'input': 'telegram',
                 'status': 'completed', 'text': 'Готово'}
        if final_first:
            # Simulate a retry of an already persisted plan for the previous
            # occupant of the run. It must be rebuilt with the guest route.
            final['deliveries'] = bridge.delivery_plan(message(1), final['text'])
        send = Mock()
        with patch.object(notify, 'Outbox', return_value=self.box), \
                patch.object(tglib, 'deliver_part', send), patch.object(bridge, 'rich_enabled', return_value=False):
            if not final_first:
                self.assertTrue(notify.deliver_due(self.box))
                send.assert_not_called()
                self.assertFalse(self.box.is_sent(old_run))
            self.with_db("UPDATE orchestration_v2_projection_runs SET status='completed' WHERE run_id='run-1'")
            self.box.enqueue(final, delay=0)
            if cursor:
                with self.box.connect() as db:
                    db.execute("UPDATE deliveries SET cursor=? WHERE run_id=?", (cursor, new_run))
                with patch('notify.sys.stderr'):
                    self.assertFalse(notify.deliver_due(self.box))
                send.assert_not_called()
                with self.box.connect() as db:
                    self.assertEqual(db.execute('SELECT status FROM deliveries WHERE run_id=?',
                                                (new_run,)).fetchone()[0], 'manual_review')
                return
            self.assertTrue(notify.deliver_due(self.box))
            self.assertFalse(notify.deliver_due(self.box))
        self.assertEqual(self.box.replacement_runs(), {old_run: new_run})
        self.assertEqual(self.box.route(new_run), msg)
        with self.box.connect() as db:
            self.assertEqual(db.execute('SELECT status FROM deliveries WHERE run_id=?',
                                        (old_run,)).fetchone()[0], 'dropped')
        send.assert_called_once()
        sent_method, data = send.call_args.args
        self.assertEqual(sent_method, method)
        for field, value in address.items():
            self.assertEqual(data[field], value)
        self.assertTrue(self.box.is_sent(old_run))

    def test_moved_private_input_keeps_original_reply(self):
        self.check_moved_input(message(2), 'sendMessage',
                               {'chat_id': OWNER, 'reply_parameters': {
                                   'message_id': 2, 'allow_sending_without_reply': True}})

    def test_moved_guest_input_keeps_original_inline_reply(self):
        msg = message(2, guest_query_id='query', guest_inline_message_id='inline',
                      chat={'id': -777, 'type': 'guest'})
        self.check_moved_input(msg, 'editMessageText', {'inline_message_id': 'inline'}, final_first=True)

    def test_moved_input_stops_if_old_delivery_has_a_receipt(self):
        self.check_moved_input(message(2), None, {}, final_first=True, cursor=1)

    def submit(self, mid, text='Продолжение', *, msg=None, prompt=None):
        msg = msg or message(mid, text)
        key = self.key(mid)
        bridge.pending_add(key, bridge.pending_entry(msg, text, prompt, received=mid))
        bridge.work(msg, text, key, prompt)
        return bridge.load_pending()[key]

    def test_merge_preserves_markers_pending_and_delivery(self):
        self.submit(1, 'Работает')
        self.submit(2, 'Первое')
        self.submit(3, 'Второе')
        self.submit(4, 'Третье')
        self.assertEqual(self.transport.send.call_count, 2)
        self.assertEqual(self.edit.call_count, 2)
        text = master_queue.last_queued_message(MASTER)['text']
        self.assertEqual(text.count('Правила ответа'), 1)
        self.assertEqual(text.count('[tg-flow:'), 0)
        self.assertLess(text.index('Первое'), text.index('Второе'))
        self.assertLess(text.index('Второе'), text.index('Третье'))
        for mid in (2, 3, 4):
            identity = f"{bridge.BOT['id']}:{OWNER}:{mid}"
            self.assertIn(f'[tochi-input:{digest(identity)}]', text)
            self.assertEqual(json.loads(self.flow_store.read_input(identity)['receipt'])['runId'], 'run-2')
        self.assertEqual(self.box.route('run-2')['message_id'], 2)
        self.box.enqueue({'runId': 'run-2', 'text': 'Ответ'})
        self.assertTrue(self.box.dispatch(Mock(), lambda event: [], 'run-2'))
        bridge.recover_pending()
        self.assertEqual([bridge.load_pending()[self.key(mid)]['stage'] for mid in (2, 3, 4)],
                         ['delivered'] * 3)

    def test_queue_created_before_rollout_can_merge(self):
        self.submit(1)
        self.submit(2)
        bridge.pending_update(self.key(2), queue_body_end=None, queue_wire=None, coalesce_until=3)
        self.assertEqual(self.submit(3)['run_id'], 'run-2')

    def test_unknown_edit_waits_for_receipt_then_recovers(self):
        self.submit(1)
        self.submit(2)
        self.edit.side_effect = RuntimeError('socket closed')
        item = self.submit(3)
        self.assertEqual(item['stage'], 'receipt_unknown')
        self.assertEqual(self.transport.send.call_count, 2)
        call = self.edit.call_args
        self.edit_run(*call.args, **call.kwargs)
        bridge.reconcile_queue_edits()
        self.assertEqual(bridge.load_pending()[self.key(3)]['run_id'], 'run-2')
        self.assertEqual(self.transport.send.call_count, 2)

    def test_edit_interrupted_before_dispatch_reuses_command(self):
        self.submit(1)
        self.submit(2)
        self.edit.side_effect = RuntimeError('socket closed before dispatch')
        self.assertEqual(self.submit(3)['stage'], 'receipt_unknown')
        saved = self.edit.call_args
        self.edit.side_effect = self.edit_run
        bridge.reconcile_queue_edits()
        self.assertEqual(bridge.load_pending()[self.key(3)]['run_id'], 'run-2')
        self.assertEqual(self.edit.call_args, saved)
        self.assertEqual(self.transport.send.call_count, 2)

    def test_crash_after_flow_claim_before_merge_plan_recovers(self):
        self.submit(1)
        self.submit(2)
        with patch.object(bridge, 'merge_private_queue', side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.submit(3)
        item = bridge.load_pending()[self.key(3)]
        self.assertEqual(item['stage'], 'receipt_unknown')
        self.assertFalse(item.get('queue_edit'))
        self.assertEqual(self.flow_store.read_input(item['queue_planning']['identity'])['state'], 'UNKNOWN')
        with patch.object(bridge.threading, 'Thread') as worker:
            bridge.recover_pending()
        call = worker.call_args.kwargs
        call['target'](*call['args'])
        self.assertEqual(bridge.load_pending()[self.key(3)]['run_id'], 'run-3')

    def test_later_message_waits_for_unknown_edit_to_resolve(self):
        self.submit(1)
        self.submit(2)
        self.edit.side_effect = RuntimeError('socket closed')
        self.assertEqual(self.submit(3)['stage'], 'receipt_unknown')
        waiting = threading.Event()
        original_wait = bridge.pending_changed.wait

        def wait():
            waiting.set()
            return original_wait()

        msg = message(4, 'Четвёртое')
        bridge.pending_add(self.key(4), bridge.pending_entry(msg, msg['text'], received=4))
        fourth = threading.Thread(target=bridge.work, args=(msg, msg['text'], self.key(4)), daemon=True)
        with patch.object(bridge.pending_changed, 'wait', side_effect=wait):
            fourth.start()
            self.assertTrue(waiting.wait(2))
            self.assertEqual(self.transport.send.call_count, 2)
            self.with_db("UPDATE orchestration_v2_projection_runs SET status='running' WHERE run_id='run-2';")
            self.edit.side_effect = self.edit_run
            bridge.reconcile_queue_edits()
            fourth.join(3)
        self.assertFalse(fourth.is_alive())
        text = master_queue.last_queued_message(MASTER)['text']
        self.assertLess(text.index('Продолжение'), text.index('Четвёртое'))
        self.assertEqual(bridge.load_pending()[self.key(3)]['run_id'], 'run-3')
        self.assertEqual(bridge.load_pending()[self.key(4)]['run_id'], 'run-3')

    def test_run_start_during_edit_falls_back_once(self):
        self.submit(1)
        self.submit(2)

        def starts_first(*args, **kwargs):
            self.with_db("UPDATE orchestration_v2_projection_runs SET status='running' WHERE run_id='run-2';")
            return self.edit_run(*args, **kwargs)

        self.edit.side_effect = starts_first
        item = self.submit(3, 'Отдельный ход')
        self.assertEqual(self.transport.send.call_count, 3)
        self.assertEqual(item['run_id'], 'run-3')
        self.assertIsNone(item['queue_edit'])

    def test_change_visible_before_dispatch_preserves_external_edit(self):
        self.submit(1)
        self.submit(2)
        original = master_queue.edit_queued

        def changed_first(thread, edit):
            self.with_db("""
                UPDATE orchestration_v2_projection_messages
                SET payload_json=json_set(payload_json,'$.text','external edit') WHERE run_id='run-2';
            """)
            return original(thread, edit)

        with patch.object(master_queue, 'edit_queued', side_effect=changed_first):
            self.assertEqual(self.submit(3)['run_id'], 'run-3')
        self.edit.assert_not_called()

    def test_new_app_turn_visible_before_dispatch_stays_ahead(self):
        self.submit(1)
        self.submit(2)
        original = master_queue.edit_queued

        def app_first(thread, edit):
            self.with_db("""
                INSERT INTO orchestration_v2_projection_runs
                VALUES('app-run','test-master',10,'queued','{"userMessageId":"app-msg"}');
                INSERT INTO orchestration_v2_projection_messages
                VALUES('app-msg','test-master','app-run','user','1970','{"text":"[Приложение · запись]"}');
            """)
            return original(thread, edit)

        with patch.object(master_queue, 'edit_queued', side_effect=app_first):
            self.assertEqual(self.submit(3)['run_id'], 'run-3')
        self.edit.assert_not_called()

    def test_followup_merges_into_replayed_queue_entry(self):
        self.submit(1)
        self.submit(2, 'Первое')
        bridge.pending_update(self.key(2), target_thread='old', run_id='old-run')
        self.box.suppress_cancelled('old-run')
        self.box.register_replay('old-run', 'run-2', message(2))
        self.assertEqual(self.submit(3, 'Второе')['run_id'], 'run-2')
        text = master_queue.last_queued_message(MASTER)['text']
        self.assertLess(text.index('Первое'), text.index('Второе'))

    def test_lost_reply_after_success_is_reconciled(self):
        self.submit(1)
        self.submit(2)

        def lost_reply(*args, **kwargs):
            self.edit_run(*args, **kwargs)
            raise RuntimeError('socket closed')

        self.edit.side_effect = lost_reply
        self.assertEqual(self.submit(3)['run_id'], 'run-2')
        self.assertEqual(self.transport.send.call_count, 2)

    def test_protected_inputs_and_queue_order(self):
        self.submit(1)
        self.submit(2)
        group = message(3, chat={'id': OWNER, 'type': 'group'})
        button_prompt = '[Telegram · личка] Да\n[кнопка: подтверждено ровно это]'
        for mid, extra in ((3, {'msg': group}), (4, {'prompt': button_prompt}),
                           (5, {'text': '[Приложение · статус]'})):
            self.assertEqual(self.submit(mid, **extra)['run_id'], f'run-{mid}')
        self.assertEqual(self.submit(6)['run_id'], 'run-6')
        self.edit.assert_not_called()
        self.assertIn(button_prompt, self.transport.send.call_args_list[3].args[1])
        self.assertFalse(master_queue.private_input(message(7, guest_query_id='guest'), OWNER))

    def test_size_count_and_flag(self):
        self.submit(1)
        self.submit(2)
        self.assertEqual(self.submit(3, 'а' * 12_000)['run_id'], 'run-3')
        self.edit.assert_not_called()
        self.submit(4)
        for mid in range(5, 12):
            self.assertEqual(self.submit(mid)['run_id'], 'run-4')
        self.assertEqual(self.submit(12)['run_id'], 'run-5')
        with patch.dict(tglib.CONFIG, queue_merge=False):
            self.assertEqual(self.submit(13)['run_id'], 'run-6')
        self.assertEqual(self.edit.call_count, 7)

    def test_watchdog_counts_inputs_and_sends_once(self):
        self.submit(1)
        self.submit(2)
        self.submit(3)
        with patch.object(tglib, 'send_text') as send:
            self.assertFalse(watchdog.check_queue(self.root, now=301))
            self.assertTrue(watchdog.check_queue(self.root, now=361))
            self.assertFalse(watchdog.check_queue(self.root, now=421))
        send.assert_called_once_with(OWNER, 'Мастер занят 6 мин. Сообщений в очереди — 2.')

    def test_watchdog_retries_only_when_telegram_rejected(self):
        self.submit(1)
        self.submit(2)
        with patch.object(tglib, 'send_text', side_effect=[
            tglib.TelegramError('sendMessage: 429 Too Many Requests', rejected=True), TimeoutError()
        ]) as send:
            with self.assertRaises(tglib.TelegramError):
                watchdog.check_queue(self.root, now=361)
            with self.assertRaises(TimeoutError):
                watchdog.check_queue(self.root, now=421)
            self.assertFalse(watchdog.check_queue(self.root, now=481))
            self.assertEqual(send.call_count, 2)

    def test_watchdog_counts_replayed_input_and_reserves_progress_key(self):
        self.submit(1)
        self.submit(2)
        bridge.pending_update(self.key(2), target_thread='old', run_id='old-run')
        self.box.suppress_cancelled('old-run')
        self.box.register_replay('old-run', 'run-2', message(2))
        with patch.object(tglib, 'send_text') as send:
            self.assertTrue(watchdog.check_queue(self.root, now=361))
        send.assert_called_once_with(OWNER, 'Мастер занят 6 мин. Сообщений в очереди — 1.')
        self.box.enqueue({'runId': 'progress:run-1', 'text': 'Ход работы'}, delay=0)
        self.assertIsNone(self.box.claim('progress:run-1'))

    def test_watchdog_skips_progress_pending_in_outbox(self):
        self.submit(1)
        self.submit(2)
        self.box.enqueue({'runId': 'progress:run-1', 'text': 'Ход работы'})
        with patch.object(tglib, 'send_text') as send:
            self.assertFalse(watchdog.check_queue(self.root, now=361))
        send.assert_not_called()

    def test_watchdog_skips_existing_progress(self):
        self.submit(1)
        self.submit(2)
        event = {'runId': 'progress:run-1', 'text': 'Ход работы',
                 'deliveries': [{'method': 'sendMessage', 'data': {}}]}
        self.box.enqueue(event, delay=0)
        self.box.dispatch(Mock(return_value={'message_id': 5}), lambda payload: payload['deliveries'])
        with patch.object(tglib, 'send_text') as send:
            self.assertFalse(watchdog.check_queue(self.root, now=361))
        send.assert_not_called()


if __name__ == '__main__':
    unittest.main()
