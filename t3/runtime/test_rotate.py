"""Offline acceptance for thread rotation. Tests never send to real T3 or Telegram."""
import importlib.machinery
import importlib.util
import io
import json
import os
import sqlite3
import subprocess
import tempfile
import threading
import time
import unittest
from argparse import Namespace
from contextlib import closing, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import test_support
import bridge
import rotation_common as common
import rotation_shadow
from delivery import Outbox
from flow_store import FlowStore

spec = importlib.util.spec_from_file_location('rotate_thread', Path(__file__).with_name('rotate-thread.py'))
master = importlib.util.module_from_spec(spec)
spec.loader.exec_module(master)
SELECTION = {'instanceId': 'provider-a', 'model': 'model-a',
             'options': [{'id': 'thinking_level', 'value': 'xhigh'}, {'id': 'other', 'value': False}]}
FALLBACK = {'instanceId': 'provider-b', 'model': 'model-b',
            'options': [{'id': 'effort', 'value': 'high'}, {'id': 'fastMode', 'value': False}]}
OLD = 'old-master'
NEW = 'new-master'
STAMP = '2024-11-28T01:00:00Z'


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        loader = importlib.machinery.SourceFileLoader('test_memory', str(master.MEMORY))
        spec = importlib.util.spec_from_loader('test_memory', loader)
        self.memory = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.memory)
        self.memory.DB = root / '.private/tochi-memory.sqlite'
        self.addCleanup(os.umask, os.umask(0o077))
        self.db = self.enterContext(closing(self.memory.connect()))
        self.assertEqual(self.memory.DB.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.memory.DB.parent.stat().st_mode & 0o777, 0o700)

    def test_repeat_dump_keeps_one_copy_and_default_search_hides_probes(self):
        data = {'thread': {'title': 'Test'}, 'messages': [
            {'role': 'user', 'text': 'Сверить сметы'},
            {'role': 'assistant', 'text': '[[ack:abcd]]'}]}
        with patch.object(self.memory, 't3_show', return_value=data), redirect_stdout(io.StringIO()):
            for _ in range(2):
                self.memory.cmd_dump(self.db, Namespace(thread=OLD))
        self.assertEqual(self.db.execute('SELECT count(*) FROM messages').fetchone()[0], 2)
        self.assertEqual(self.db.execute('SELECT count(*) FROM search').fetchone()[0], 2)
        for word, include_all, visible in [('сметы', False, True), ('ack', False, False), ('ack', True, True)]:
            with redirect_stdout(io.StringIO()) as result:
                self.memory.cmd_search(self.db, Namespace(query=word, limit=10, all=include_all))
            self.assertEqual(bool(result.getvalue()), visible)

    def test_summary_is_readable_after_reopening_database(self):
        with self.db, redirect_stdout(io.StringIO()):
            self.memory.cmd_summary(self.db, Namespace(thread=OLD, text='Сверить сметы'))
            self.memory.cmd_summary(self.db, Namespace(thread=NEW, text='Другой диалог'))
        with closing(self.memory.connect()) as db, redirect_stdout(io.StringIO()) as result:
            self.memory.cmd_latest(db, Namespace(thread=OLD))
        self.assertIn('Сверить сметы', result.getvalue())
        self.assertNotIn('Другой диалог', result.getvalue())


class DecisionTest(unittest.TestCase):
    def test_local_zone_from_profile_with_environment_override(self):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = root / 'config.json'
        with patch.dict(os.environ, TZ=''):
            self.assertEqual(str(common.local_zone(cfg)), 'UTC')
            common.write_json(cfg, {'timezone': 'Etc/GMT+2'})
            self.assertEqual(str(common.local_zone(cfg)), 'Etc/GMT+2')
            os.environ['TZ'] = 'UTC'
            self.assertEqual(str(common.local_zone(cfg)), 'UTC')
            os.environ['TZ'] = 'Invalid/Example'
            self.assertEqual(common.local_zone(cfg).key, 'UTC')

    def test_absent_options_match_empty_list_only(self):
        minimal = {'instanceId': 'provider', 'model': 'test'}
        self.assertTrue(rotation_shadow.selection_allowed(minimal, {**minimal, 'options': []}))
        self.assertFalse(rotation_shadow.selection_allowed(minimal, {**minimal, 'options': None},
                                                           path=Path(test_support.PRIVATE) / 'missing'))

    def test_queue_boundary_tracks_last_useful_progress(self):
        self.assertEqual(rotation_shadow.decide(0, 1000, 701, 0, [])[0], 'skip')
        self.assertEqual(rotation_shadow.decide(0, 1000, 700, 0, [])[0], 'rotate')
        self.assertEqual(rotation_shadow.decide(0, 1000, 500, 701, [])[0], 'skip')
        self.assertEqual(rotation_shadow.decide(0, 1000, 500, 700, [])[0], 'rotate')

    def test_running_threshold_counts_from_latest_progress(self):
        self.assertEqual(rotation_shadow.decide(0, 1000, None, 0, [(101, 0)])[0], 'skip')
        self.assertEqual(rotation_shadow.decide(0, 1000, None, 0, [(100, 0)])[0], 'rotate')
        self.assertEqual(rotation_shadow.decide(0, 1000, None, 0, [(100, 101)])[0], 'skip')

    def test_twelve_hour_boundary_and_fixed_grace(self):
        boundary = rotation_shadow.AGE
        self.assertEqual(rotation_shadow.decide(0, boundary - 1, None, 0, [])[0], 'skip')
        self.assertEqual(rotation_shadow.decide(0, boundary, boundary - 1, 0, [])[0], 'rotate')
        self.assertEqual(rotation_shadow.decide(0, boundary, None, 0, [(100, 0)])[0], 'rotate')
        self.assertEqual(rotation_shadow.decide(0, boundary + 299, None, 0, [(100, boundary - 200)])[0], 'defer')
        self.assertEqual(rotation_shadow.decide(0, boundary + 300, None, 0, [(100, boundary + 299)])[0], 'rotate')

    def test_context_tokens_and_turn_count_thresholds_respect_idle_safety(self):
        # Ниже порогов: пропуск
        self.assertEqual(rotation_shadow.decide(0, 1000, None, 0, [], last_input_tokens=250_000, turn_count=59)[0], 'skip')
        # >250k токенов при простое -> rotate
        dec, reason = rotation_shadow.decide(0, 1000, None, 0, [], last_input_tokens=250_001, turn_count=10)
        self.assertEqual(dec, 'rotate')
        self.assertIn('context tokens', reason)
        # >=60 ходов при простое -> rotate
        dec, reason = rotation_shadow.decide(0, 1000, None, 0, [], last_input_tokens=100_000, turn_count=60)
        self.assertEqual(dec, 'rotate')
        self.assertIn('turns >= 60', reason)
        # Активный ход -> defer (не ломаем текущий ход)
        self.assertEqual(rotation_shadow.decide(0, 1000, None, 0, [(950, 990)], last_input_tokens=300_000, turn_count=65)[0], 'defer')
        # Входящее в очереди или незавершённый pending -> defer
        self.assertEqual(rotation_shadow.decide(0, 1000, 990, 0, [], last_input_tokens=300_000, turn_count=10)[0], 'defer')
        self.assertEqual(rotation_shadow.decide(0, 1000, None, 0, [], last_input_tokens=300_000, turn_count=10, has_pending=True)[0], 'defer')


class ProjectionTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.t3 = self.root / 't3.sqlite'
        self.config = self.root / 'config.json'
        self.pending = self.root / 'pending.json'
        self.attempt = self.root / 'attempt.json'
        self.box = Outbox(self.root / 'delivery.sqlite')
        common.write_json(self.config, {'master_thread': OLD, 'master_model_selection': SELECTION})
        self.enterContext(patch.object(common, 'T3_DB', self.t3))
        self.enterContext(patch.multiple(master, CONFIG=self.config, PENDING=self.pending, ATTEMPT=self.attempt,
                                         PRIVATE=self.root, ROUTE_LOCK=self.root / 'route.lock',
                                         CONFIG_LOCK=self.root / 'config.lock'))
        with closing(sqlite3.connect(self.t3)) as db, db:
            db.executescript("""
                CREATE TABLE orchestration_v2_projection_threads (
                    thread_id TEXT, payload_json TEXT, project_id TEXT, created_at TEXT,
                    runtime_mode TEXT, interaction_mode TEXT, active_provider_thread_id TEXT,
                    deleted_at TEXT, archived_at TEXT
                );
                CREATE TABLE orchestration_v2_projection_runs (
                    run_id TEXT, thread_id TEXT, status TEXT, requested_at TEXT, completed_at TEXT, payload_json TEXT, ordinal INTEGER
                );
                CREATE TABLE orchestration_v2_projection_messages (
                    message_id TEXT, thread_id TEXT, run_id TEXT, role TEXT, created_at TEXT, payload_json TEXT
                );
                CREATE TABLE orchestration_v2_projection_turn_items (
                    thread_id TEXT, run_id TEXT, type TEXT, status TEXT, updated_at TEXT, payload_json TEXT
                );
                CREATE TABLE orchestration_v2_projection_provider_threads (
                    provider_thread_id TEXT, status TEXT, updated_at TEXT
                );
                CREATE TABLE orchestration_v2_projection_provider_turns (
                    provider_turn_id TEXT, thread_id TEXT, ordinal INTEGER, status TEXT, payload_json TEXT
                );
                CREATE TABLE orchestration_v2_projection_run_attempts (run_id TEXT, payload_json TEXT);
                CREATE TABLE orchestration_command_receipts (
                    command_id TEXT, aggregate_id TEXT, aggregate_kind TEXT, command_type TEXT, status TEXT
                );
                CREATE TABLE scheduled_tasks (
                    enabled INTEGER, thread_id TEXT, next_run_at TEXT, schedule_json TEXT
                );
            """)
        self.make_thread(OLD, SELECTION)

    def insert(self, sql, *args):
        with closing(sqlite3.connect(self.t3)) as db, db:
            db.execute(sql, args)

    def make_thread(self, key, selection):
        self.insert('INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?,?,?,?,?,NULL,NULL)',
                    key, json.dumps({'modelSelection': selection}), 'project', STAMP, 'full-access', 'default', 'provider')

    def add_run(self, run, status, start=None):
        self.insert('INSERT INTO orchestration_v2_projection_runs (run_id,thread_id,status,requested_at,completed_at,payload_json,ordinal) VALUES (?,?,?,?,NULL,?,NULL)',
                    run, OLD, status, STAMP, json.dumps({'startedAt': start}))

    def test_second_cutover_uses_replacement_run_not_retired_run(self):
        msg = {'chat': {'id': -22, 'type': 'group'}, 'message_id': 5}
        self.box.suppress_cancelled('first')
        self.box.register_replay('first', 'second', msg)
        self.add_run('second', 'queued')
        pending = {'input': {'stage': 'accepted', 'target_thread': 'earlier', 'run_id': 'first'}}
        with common.projection() as db:
            _, refs = master.delivery_state(db, OLD, pending, self.box)
        self.assertEqual(refs, [{'input': 'input', 'runId': 'second', 'stage': 'accepted', 'status': 'queued'}])
        self.box.suppress_cancelled('second')
        self.box.register_replay('second', 'third', msg)
        self.box.enqueue({'runId': 'third'}, delay=0)
        self.box.sent('third')
        self.assertTrue(self.box.is_sent('first'))

    def test_evaluate_triggers_on_250k_tokens_or_60_turns_when_idle(self):
        within_12h = common.timestamp(STAMP) + 3600
        # 1) 260k входных токенов на последнем ходе, тред простаивает -> rotate
        self.insert('INSERT INTO orchestration_v2_projection_provider_turns VALUES (?,?,?,?,?)',
                    'pt-1', OLD, 1, 'completed', json.dumps({'turnTokenUsage': {'inputTokens': 260_000}}))
        with patch.object(rotation_shadow.time, 'time', return_value=within_12h):
            res, _ = master.evaluate(OLD)
        self.assertEqual(res['decision'], 'rotate')
        self.assertEqual(res['last_input_tokens'], 260_000)
        self.assertEqual(res['turn_count'], 1)
        self.assertIn('context tokens', res['reason'])

        # 2) При активном ходе — defer
        self.add_run('active-1', 'running', '2024-11-28T01:59:00Z')
        with patch.object(rotation_shadow.time, 'time', return_value=within_12h):
            res_busy, _ = master.evaluate(OLD)
        self.assertEqual(res_busy['decision'], 'defer')
        self.insert("UPDATE orchestration_v2_projection_runs SET status='completed' WHERE run_id='active-1'")

        # 3) При незавершённом pending входе (receipt_unknown) — defer
        common.write_json(self.pending, {'u1': {'stage': 'receipt_unknown', 'target_thread': OLD}})
        with patch.object(rotation_shadow.time, 'time', return_value=within_12h):
            res_pend, _ = master.evaluate(OLD)
        self.assertEqual(res_pend['decision'], 'defer')
        common.write_json(self.pending, {})

        # 4) 60 ходов с малым числом токенов -> rotate
        self.insert('DELETE FROM orchestration_v2_projection_provider_turns')
        for i in range(1, 61):
            self.insert('INSERT INTO orchestration_v2_projection_provider_turns VALUES (?,?,?,?,?)',
                        f'pt-{i}', OLD, i, 'completed', json.dumps({'turnTokenUsage': {'inputTokens': 50_000}}))
        with patch.object(rotation_shadow.time, 'time', return_value=within_12h):
            res_turns, _ = master.evaluate(OLD)
        self.assertEqual(res_turns['decision'], 'rotate')
        self.assertEqual(res_turns['turn_count'], 60)
        self.assertIn('turns >= 60', res_turns['reason'])

    def test_acp_reconnect_and_open_tool_do_not_count_as_progress(self):
        self.add_run('r', 'running', STAMP)
        recent = '2024-11-28T01:15:01Z'
        self.insert('INSERT INTO orchestration_v2_projection_provider_threads VALUES (?,?,?)', 'provider', 'active', recent)
        for kind, status in [('notification', 'completed'), ('dynamic_tool', 'running'), ('checkpoint', 'completed')]:
            self.insert('INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?,?)',
                        OLD, 'r', kind, status, recent, '{}')
        with patch.object(master.time, 'time', return_value=common.timestamp(recent)):
            result, _ = master.evaluate(OLD)
            self.assertEqual(result['reason'], 'active run without progress for 15m')
            self.insert('INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?,?)',
                        OLD, 'r', 'dynamic_tool', 'completed', recent, '{}')
            self.assertEqual(master.evaluate(OLD)[0]['decision'], 'skip')

    def test_pinned_config_mismatch_is_read_only_even_if_forced(self):
        common.write_json(self.config, {'master_thread': OLD, 'master_model_selection': {
            **SELECTION, 'options': [{'id': 'thinking_level', 'value': 'high'}]}})
        within_grace = common.timestamp(STAMP) + rotation_shadow.AGE + 60
        with patch.object(rotation_shadow.time, 'time', return_value=within_grace), \
             patch.object(master, 'ensure_thread') as create, redirect_stdout(io.StringIO()):
            self.assertEqual(master.rotate(OLD, force=True), 0)
        create.assert_not_called()
        self.assertFalse(self.attempt.exists())

    def test_successor_uses_exact_selection_at_creation_and_fails_on_type_change(self):
        with common.projection() as db:
            info = common.thread_info(db, OLD)
        attempt = {'new': NEW, 'selection': SELECTION}

        def create(kind, thread, key, **payload):
            self.assertEqual((kind, thread, key), ('thread.create', NEW, NEW + ':create'))
            self.assertEqual(common.canonical(payload['modelSelection']), common.canonical(SELECTION))
            self.make_thread(NEW, SELECTION)

        with patch.object(common, 'dispatch', side_effect=create) as dispatch:
            common.ensure_thread(attempt, info, 'test')
            common.ensure_thread(attempt, info, 'test')
        dispatch.assert_called_once()
        wrong = {**SELECTION, 'options': [SELECTION['options'][0], {'id': 'other', 'value': 0}]}
        with self.assertRaisesRegex(RuntimeError, 'configuration differs'):
            common.ensure_thread({**attempt, 'selection': wrong}, info, 'test')

    def test_provider_failure_keeps_route_and_resumes_same_candidate(self):
        with patch.object(master, 'ensure_thread') as ensure, patch.object(master, 'prepare_handoff', return_value=self.root), \
             patch.object(master, 'verify_provider', side_effect=RuntimeError('provider unavailable')), \
             patch.object(master, 'migrate_schedules') as migrate, redirect_stdout(io.StringIO()):
            self.assertEqual(master.rotate(OLD, force=True), 1)
            prior = common.read_json(self.attempt)
            common.write_json(self.attempt, {**prior, 'retry_after': 0})
            self.assertEqual(master.rotate(OLD, force=True), 1)
        self.assertEqual(common.read_json(self.config)['master_thread'], OLD)
        self.assertEqual(common.read_json(self.attempt)['new'], prior['new'])
        self.assertEqual({c.args[0]['new'] for c in ensure.call_args_list}, {prior['new']})
        migrate.assert_not_called()

    def test_successor_has_master_route_before_replays_can_start(self):
        self.make_thread(NEW, SELECTION)
        handoff = self.root / 'handoff.json'
        common.write_json(handoff, {})
        common.write_json(self.attempt, {'old': OLD, 'new': NEW, 'selection': SELECTION,
                                         'tasks': {}, 'handoff': str(handoff)})

        def reconcile(old, attempt, *args, **kwargs):
            attempt['replays'] = {}
            return []

        def replay(*args):
            self.assertEqual(common.read_json(self.config)['master_thread'], NEW)

        with patch.multiple(master, evaluate=lambda *_: ({'model_mismatch': False, 'decision': 'rotate'}, {'selection': SELECTION}),
                            ensure_thread=lambda *_: None, prepare_handoff=lambda *_: handoff,
                            verify_provider=lambda *_: None, migrate_schedules=lambda *_: None,
                            schedules=lambda: {}, verify_schedules=lambda *_: None, schedule_runs=lambda *_: [],
                            other_receipts=lambda *_: {}, reconcile=reconcile, replay=replay,
                            finish_publication=lambda *_: None, Outbox=lambda: self.box), redirect_stdout(io.StringIO()):
            self.assertEqual(master.rotate(OLD), 0)
        self.assertEqual(common.read_json(self.config)['master_thread'], NEW)

    def test_cancel_requires_command_receipt_and_never_replays_running_or_unknown(self):
        self.add_run('queued', 'queued')
        self.add_run('running', 'running', STAMP)
        msg = {'chat': {'id': -22, 'type': 'group'}, 'message_id': 5}
        item = {'stage': 'accepted', 'target_thread': OLD, 'input': msg, 'prompt': '[Telegram · group] вопрос'}
        common.write_json(self.pending, {'queued-input': {**item, 'run_id': 'queued'},
                                         'running-input': {**item, 'run_id': 'running'},
                                         'unknown-input': {**item, 'stage': 'receipt_unknown'}})
        attempt = {'new': NEW}

        def cancel(kind, thread, command, *, runId):
            self.assertEqual((kind, thread, runId), ('queued-run.cancel', OLD, 'queued'))
            self.insert("UPDATE orchestration_v2_projection_runs SET status='cancelled' WHERE run_id=?", runId)
            self.insert("INSERT INTO orchestration_command_receipts VALUES (?,?,'thread',?,'accepted')",
                        command, OLD, kind)
            raise subprocess.TimeoutExpired('rpc', 8)

        with patch.object(master, 'dispatch', side_effect=cancel) as dispatch:
            refs = master.reconcile(OLD, attempt, self.attempt, self.box)
            master.reconcile(OLD, attempt, self.attempt, self.box)
        dispatch.assert_called_once()
        self.assertEqual(attempt['replays']['queued']['input'], 'queued-input')
        self.assertEqual({ref['input'] for ref in refs}, {'queued-input', 'running-input', 'unknown-input'})
        for event in ({'runId': 'queued'}, {'runId': 'progress:queued', 'originRunId': 'queued'}):
            self.box.enqueue(event, delay=0)
        self.assertIsNone(self.box.claim())

    def test_cancel_event_cannot_beat_durable_replay_plan(self):
        self.add_run('queued', 'queued')
        msg = {'chat': {'id': 22, 'type': 'private'}, 'message_id': 5}
        prompt = '[Telegram · личка] вопрос'
        common.write_json(self.pending, {'input': {'stage': 'accepted', 'target_thread': OLD,
                                                   'run_id': 'queued', 'prompt': prompt, 'input': msg}})
        attempt = {'new': NEW}
        notifier_reloads = []

        def cancel(kind, thread, command, *, runId):
            self.assertEqual(notifier_reloads, ['loaded'])
            saved = common.read_json(self.attempt)['cancel_intents'][runId]
            self.assertEqual((saved['prompt'], saved['message']), (prompt, msg))
            self.insert("UPDATE orchestration_v2_projection_runs SET status='cancelled' WHERE run_id=?", runId)
            self.insert("INSERT INTO orchestration_command_receipts VALUES (?,?,'thread',?,'accepted')",
                        command, OLD, kind)
            self.box.enqueue({'runId': runId, 'status': 'cancelled'}, delay=0)
            self.assertIsNone(self.box.claim(runId))

        def submit(thread, message_id, text):
            self.assertEqual((thread, text), (NEW, prompt))
            self.insert('INSERT INTO orchestration_v2_projection_runs (run_id,thread_id,status,requested_at,completed_at,payload_json,ordinal) VALUES (?,?,?,?,NULL,?,NULL)',
                        'replacement', NEW, 'queued', STAMP, '{}')
            self.insert('INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)',
                        message_id, NEW, 'replacement', 'user', STAMP, '{}')

        with patch.object(master, 'dispatch', side_effect=cancel), \
             patch.object(master, 'send_message', side_effect=submit) as send:
            master.reconcile(OLD, attempt, self.attempt, self.box,
                             reload_notifier=lambda: notifier_reloads.append('loaded'))
            common.write_json(self.pending, {})
            master.replay(attempt, self.attempt, self.box)
            master.replay(attempt, self.attempt, self.box)
        send.assert_called_once()
        self.assertEqual(self.box.route('replacement'), msg)
        self.assertIsNone(self.box.claim('queued'))
        self.box.enqueue({'runId': 'replacement', 'status': 'completed'}, delay=0)
        self.assertIsNotNone(self.box.claim('replacement'))

    def test_resume_after_already_sent_cancel_notice_recovers_turn(self):
        self.add_run('queued', 'cancelled')
        msg = {'chat': {'id': 22, 'type': 'private'}, 'message_id': 5}
        self.box.enqueue({'runId': 'queued', 'status': 'cancelled'}, delay=0)
        self.assertIsNotNone(self.box.claim('queued'))
        self.box.advance('queued', 1)
        self.box.sent('queued')
        self.insert("INSERT INTO orchestration_command_receipts VALUES (?,?,'thread',?,'accepted')",
                    NEW + ':cancel:queued', OLD, 'queued-run.cancel')
        attempt = {'new': NEW, 'cancel_intents': {'queued': {'input': 'input',
                   'prompt': '[Telegram · личка] вопрос', 'message': msg}}}
        common.write_json(self.pending, {})
        with patch.object(master, 'dispatch') as dispatch:
            master.reconcile(OLD, attempt, self.attempt, self.box)
        dispatch.assert_not_called()
        self.assertEqual(attempt['replays']['queued']['input'], 'input')
        self.assertFalse(self.box.is_sent('queued'))
        self.assertNotIn('queued', self.box.sent_run_ids())
        self.box.register_replay('queued', 'replacement', msg)
        self.box.enqueue({'runId': 'replacement', 'status': 'completed'}, delay=0)
        self.box.sent('replacement')
        self.assertTrue(self.box.is_sent('queued'))

    def test_legacy_cancelled_entry_with_sent_notice_is_recovered(self):
        self.add_run('queued', 'cancelled')
        self.box.enqueue({'runId': 'queued', 'status': 'cancelled'}, delay=0)
        self.box.sent('queued')
        self.insert("INSERT INTO orchestration_command_receipts VALUES (?,?,'thread',?,'accepted')",
                    NEW + ':cancel:queued', OLD, 'queued-run.cancel')
        common.write_json(self.pending, {'input': {'stage': 'delivered', 'target_thread': OLD, 'run_id': 'queued',
                                                   'prompt': '[Telegram · личка] вопрос',
                                                   'input': {'chat': {'id': 22}, 'message_id': 5}}})
        attempt = {'new': NEW}
        with patch.object(master, 'dispatch') as dispatch:
            refs = master.reconcile(OLD, attempt, self.attempt, self.box)
        dispatch.assert_not_called()
        self.assertEqual(attempt['replays']['queued']['input'], 'input')
        self.assertIn('decision', refs[0])
        self.assertFalse(self.box.is_sent('queued'))

    def test_startup_releases_stale_fence_before_rotation_retry_gate(self):
        self.add_run('queued', 'completed', STAMP)
        self.assertTrue(self.box.reserve_cancellation('queued'))
        self.box.enqueue({'runId': 'queued', 'status': 'completed'}, delay=0)
        self.assertIsNone(self.box.claim('queued'))
        common.write_json(self.attempt, {'old': OLD, 'new': NEW, 'retry_after': time.time() + 600,
                          'cancel_intents': {'queued': {'input': 'input', 'prompt': 'old', 'message': {}}}})
        with patch.multiple(master, evaluate=lambda *_: ({'model_mismatch': True}, {}),
                            Outbox=lambda: self.box), redirect_stdout(io.StringIO()):
            self.assertEqual(master.rotate(OLD), 0)
        self.assertIsNotNone(self.box.claim('queued'))
        self.assertFalse(common.read_json(self.attempt)['cancel_intents'])

    def test_legacy_cancel_recovers_after_pending_pruned(self):
        self.add_run('queued', 'cancelled')
        msg = {'chat': {'id': 22}, 'message_id': 5}
        prompt = '[Telegram · личка] вопрос'
        self.box.register_route('queued', msg)
        self.insert('INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)',
                    'm', OLD, 'queued', 'user', STAMP, json.dumps({'text': prompt}))
        self.insert("INSERT INTO orchestration_command_receipts VALUES (?,?,'thread',?,'accepted')",
                    NEW + ':cancel:queued', OLD, 'queued-run.cancel')
        attempt = {'new': NEW}
        master.reconcile(OLD, attempt, self.attempt, self.box)
        self.assertEqual(attempt['replays']['queued']['message'], msg)
        self.assertEqual(attempt['replays']['queued']['prompt'], prompt)

    def test_unknown_cancellation_stops_later_cancels_and_preserves_order(self):
        for order, run in enumerate(('first', 'second'), start=1):
            self.add_run(run, 'queued')
            self.insert('UPDATE orchestration_v2_projection_runs SET ordinal=? WHERE run_id=?', order, run)
        common.write_json(self.pending, {run: {'stage': 'accepted', 'target_thread': OLD, 'run_id': run,
                          'prompt': '[Telegram · личка] ' + run, 'input': {'chat': {'id': 22}, 'message_id': i}}
                          for i, run in enumerate(('first', 'second'), start=1)})
        attempt = {'new': NEW}
        with patch.object(master, 'dispatch', side_effect=subprocess.TimeoutExpired('rpc', 8)) as dispatch:
            master.reconcile(OLD, attempt, self.attempt, self.box)
        self.assertEqual([call.kwargs['runId'] for call in dispatch.call_args_list], ['first'])
        for run in ('second', 'first'):
            self.insert("UPDATE orchestration_v2_projection_runs SET status='cancelled' WHERE run_id=?", run)
            self.insert("INSERT INTO orchestration_command_receipts VALUES (?,?,'thread',?,'accepted')",
                        NEW + ':cancel:' + run, OLD, 'queued-run.cancel')
            with patch.object(master, 'dispatch', side_effect=subprocess.TimeoutExpired('rpc', 8)):
                master.reconcile(OLD, attempt, self.attempt, self.box)
        sent = []

        def submit(thread, message_id, prompt):
            run = 'new-' + prompt.split()[-1]
            sent.append(run)
            self.add_run(run, 'queued')
            self.insert('UPDATE orchestration_v2_projection_runs SET thread_id=? WHERE run_id=?', NEW, run)
            self.insert('INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)',
                        message_id, NEW, run, 'user', STAMP, '{}')

        with patch.object(master, 'send_message', side_effect=submit):
            master.replay(attempt, self.attempt, self.box)
        self.assertEqual(sent, ['new-first', 'new-second'])

    def test_cancel_losing_start_race_releases_real_answer(self):
        self.add_run('queued', 'queued')
        msg = {'chat': {'id': 22, 'type': 'private'}, 'message_id': 5}
        common.write_json(self.pending, {'input': {'stage': 'accepted', 'target_thread': OLD, 'run_id': 'queued',
                                                   'prompt': '[Telegram · личка] вопрос', 'input': msg}})

        def starts(kind, thread, command, *, runId):
            self.insert("UPDATE orchestration_v2_projection_runs SET status='completed' WHERE run_id=?", runId)
            self.insert("INSERT INTO orchestration_command_receipts VALUES (?,?,'thread',?,'rejected')",
                        command, OLD, kind)
            self.box.enqueue({'runId': runId, 'status': 'completed'}, delay=0)
            self.assertIsNone(self.box.claim(runId))

        attempt = {'new': NEW}
        with patch.object(master, 'dispatch', side_effect=starts):
            master.reconcile(OLD, attempt, self.attempt, self.box)
        self.assertFalse(attempt['replays'])
        self.assertFalse(attempt['cancel_intents'])
        self.assertIsNotNone(self.box.claim('queued'))

    def test_protected_queue_blocks_partial_cancellation(self):
        self.add_run('queued', 'queued')
        self.add_run('app', 'queued')
        common.write_json(self.pending, {'input': {'stage': 'accepted', 'target_thread': OLD, 'run_id': 'queued',
                                                   'prompt': '[Telegram · личка] вопрос',
                                                   'input': {'chat': {'id': 22}, 'message_id': 5}}})
        saved = {'input': 'input', 'prompt': '[Telegram · личка] вопрос',
                 'message': {'chat': {'id': 22}, 'message_id': 5}}
        for intents in ({}, {'queued': saved}):
            with self.subTest(intents=intents), patch.object(master, 'dispatch') as dispatch:
                master.reconcile(OLD, {'new': NEW, 'cancel_intents': intents}, self.attempt, self.box)
                dispatch.assert_not_called()

    def test_replay_preserves_full_shared_prompt_and_both_receipts_after_second_rotation(self):
        msg = {'chat': {'id': 22, 'type': 'private'}, 'message_id': 5}
        prompt = '[Telegram · личка] первый, второй, [tochi-input:a] [tochi-input:b]'
        item = {'stage': 'accepted', 'target_thread': 'earlier', 'run_id': 'first', 'input': msg,
                'prompt': '[Telegram · личка] первый'}
        common.write_json(self.pending, {'a': item, 'b': {**item, 'queue_edit': {'runId': 'first', 'text': prompt}}})
        self.box.suppress_cancelled('first')
        self.box.register_replay('first', 'queued', msg)
        self.add_run('queued', 'queued')
        self.insert('INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)',
                    'm', OLD, 'queued', 'user', STAMP, json.dumps({'text': prompt}))
        store = FlowStore(path=Path(self.box.path))
        for identity in ('a', 'b'):
            store.input(identity, OLD, '[Telegram · личка] ' + identity)
            store.accepted(identity, {'threadId': OLD, 'runId': 'queued'})
        attempt = {'new': NEW}

        def cancel(kind, thread, command, *, runId):
            self.insert("UPDATE orchestration_v2_projection_runs SET status='cancelled' WHERE run_id=?", runId)
            self.insert("INSERT INTO orchestration_command_receipts VALUES (?,?,'thread',?,'accepted')",
                        command, OLD, kind)

        def submit(thread, message_id, text):
            self.assertEqual(text, prompt)
            self.insert('INSERT INTO orchestration_v2_projection_runs (run_id,thread_id,status,requested_at,completed_at,payload_json,ordinal) VALUES (?,?,?,?,NULL,?,NULL)',
                        'replacement', NEW, 'queued', STAMP, '{}')
            self.insert('INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)',
                        message_id, NEW, 'replacement', 'user', STAMP, '{}')

        with patch.object(master, 'dispatch', side_effect=cancel) as dispatch, \
             patch.object(master, 'send_message', side_effect=submit) as send:
            master.reconcile(OLD, attempt, self.attempt, self.box)
            master.replay(attempt, self.attempt, self.box)
        dispatch.assert_called_once()
        send.assert_called_once()
        self.assertEqual(self.box.route('replacement'), msg)
        for identity in ('a', 'b'):
            self.assertEqual(json.loads(store.read_input(identity)['receipt'])['runId'], 'replacement')

    def test_timeout_after_accepted_replay_recovers_by_message_id(self):
        msg = {'chat': {'id': -22, 'type': 'group'}, 'message_id': 5}
        common.write_json(self.pending, {'input': {'input': msg, 'prompt': '[Telegram · group] вопрос'}})
        attempt = {'new': NEW, 'replays': {'queued': 'input'}}
        self.assertTrue(self.box.suppress_cancelled('queued'))

        def submit(thread, message_id, prompt):
            self.assertEqual((thread, prompt), (NEW, '[Telegram · group] вопрос'))
            self.insert('INSERT INTO orchestration_v2_projection_runs (run_id,thread_id,status,requested_at,completed_at,payload_json,ordinal) VALUES (?,?,?,?,NULL,?,NULL)',
                        'replay-run', NEW, 'running', STAMP, '{}')
            self.insert('INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)',
                        message_id, NEW, 'replay-run', 'user', STAMP, '{}')
            raise subprocess.TimeoutExpired('rpc', 8)

        with patch.object(master, 'send_message', side_effect=submit) as send:
            with self.assertRaises(subprocess.TimeoutExpired):
                master.replay(attempt, self.attempt, self.box)
            master.replay(attempt, self.attempt, self.box)
            master.replay(attempt, self.attempt, self.box)
        send.assert_called_once()
        self.assertEqual(self.box.route('replay-run'), msg)
        self.assertEqual(common.read_json(self.attempt)['replay_receipts'], {'queued': 'replay-run'})
        self.assertFalse(self.box.is_sent('queued'))
        self.box.enqueue({'runId': 'replay-run'}, delay=0)
        self.box.sent('replay-run')
        self.assertTrue(self.box.is_sent('queued'))

    def test_replay_updates_the_flow_receipt_atomically(self):
        store = FlowStore(path=Path(self.box.path))
        store.input('input', OLD, '[Telegram · test] foo\n[tochi-input:marker]')
        store.accepted('input', {'threadId': OLD, 'runId': 'queued'})
        self.assertIn('[tochi-input:marker]', self.box.flow_prompt('queued'))
        self.box.suppress_cancelled('queued')
        self.box.register_replay('queued', 'replacement', {'chat': {'id': 1}}, target=NEW, message_id='msg')
        row = store.read_input('input')
        self.assertEqual((row['target'], json.loads(row['receipt'])['runId']), (NEW, 'replacement'))
        self.assertIsNone(self.box.flow_prompt('queued'))

    def test_schedule_run_readback_tracks_before_counter_changes(self):
        baseline = {'task': {'source': OLD, 'observed_at': STAMP, 'next': STAMP, 'count': 0}}
        task = {'task': {'threadId': NEW, 'runCount': 0, 'lastRunAt': STAMP, 'lastRunStatus': 'running'}}
        self.insert('INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)',
                    'm', OLD, 'scheduled-run', 'user', STAMP, '{"scheduledTaskId":"task"}')
        with self.assertRaisesRegex(RuntimeError, 'scheduler receipt pending'):
            common.schedule_runs(task, baseline)
        task['task']['lastRunStatus'] = 'succeeded'
        self.assertEqual(common.schedule_runs(task, baseline)[0]['runs'][0]['run_id'], 'scheduled-run')

    def test_existing_delivery_prevents_compensation(self):
        self.box.enqueue({'runId': 'claim'}, delay=0)
        self.box.claim('claim')
        self.assertFalse(self.box.suppress_cancelled('claim'))
        self.box.sent('claim')
        self.assertTrue(self.box.is_sent('claim'))
        self.assertFalse(self.box.suppress_cancelled('claim'))

    def test_dry_run_never_opens_the_rotation_lock(self):
        with patch.object(master, 'lock', side_effect=AssertionError('write')) as lock, \
             patch('sys.argv', ['rotate-thread.py', '--dry-run']), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(master.main(), 0)
        lock.assert_not_called()
        self.assertIn('"decision":', output.getvalue())

    # --- failover: ротация не блокируется, пока мастер на запасной модели ---

    def set_failover(self, active=True, fallback=FALLBACK):
        path = self.root / 'model-failover.json'
        state = {'active': active, **({'fallback': fallback} if fallback is not None else {})}
        common.write_json(path, state)
        self.enterContext(patch.object(rotation_shadow, 'FAILOVER', path))

    def put_selection(self, thread, selection):
        self.insert('UPDATE orchestration_v2_projection_threads SET payload_json=? WHERE thread_id=?',
                    json.dumps({'modelSelection': selection}), thread)

    def test_mismatch_still_defers_rotation_without_failover(self):
        self.set_failover(active=False)
        self.put_selection(OLD, FALLBACK)
        within_grace = common.timestamp(STAMP) + rotation_shadow.AGE + 60
        with patch.object(rotation_shadow.time, 'time', return_value=within_grace):
            report, _ = master.evaluate(OLD, force=True)
        self.assertTrue(report['model_mismatch'])
        self.assertEqual(report['decision'], 'defer')
        self.assertFalse(report['failover_active'])
        self.assertFalse(report['recover_pinned'])

    def test_prolonged_mismatch_recovers_pinned_model_instead_of_blocking_forever(self):
        self.set_failover(active=False)
        self.put_selection(OLD, FALLBACK)
        overdue = common.timestamp(STAMP) + rotation_shadow.AGE + rotation_shadow.MISMATCH_LIMIT
        with patch.object(rotation_shadow.time, 'time', return_value=overdue):
            report, _ = master.evaluate(OLD)
        self.assertTrue(report['model_mismatch'])
        self.assertTrue(report['recover_pinned'])
        self.assertEqual(report['decision'], 'rotate')
        self.assertIn('recover pinned', report['reason'])

        handoff = self.root / 'handoff.json'
        common.write_json(handoff, {})
        created = []

        def fake_ensure(attempt, _info, _title):
            created.append(attempt['selection'])
            self.make_thread(attempt['new'], attempt['selection'])

        def fake_reconcile(_old, attempt, *_args, **_kwargs):
            attempt['replays'] = {}
            return []

        with patch.object(rotation_shadow.time, 'time', return_value=overdue), \
             patch.multiple(master, ensure_thread=fake_ensure, prepare_handoff=lambda *_: handoff,
                            verify_provider=lambda *_: None, migrate_schedules=lambda *_: None, schedules=lambda: {},
                            verify_schedules=lambda *_: None, schedule_runs=lambda *_: [], other_receipts=lambda *_: {},
                            reconcile=fake_reconcile, replay=lambda *_: None, finish_publication=lambda *_: None,
                            Outbox=lambda: self.box), redirect_stdout(io.StringIO()):
            self.assertEqual(master.rotate(OLD), 0)
        self.assertEqual(created, [SELECTION])
        saved = common.read_json(self.config)
        self.assertNotEqual(saved['master_thread'], OLD)
        with common.projection() as db:
            self.assertEqual(common.canonical(common.thread_info(db, saved['master_thread'])['selection']),
                             common.canonical(SELECTION))

    def test_use_pinned_rotates_immediately_even_with_active_failover(self):
        self.set_failover(active=True, fallback=FALLBACK)
        self.put_selection(OLD, FALLBACK)
        fresh = common.timestamp(STAMP) + 600
        with patch.object(rotation_shadow.time, 'time', return_value=fresh):
            report, _ = master.evaluate(OLD, force=True, use_pinned=True)
        self.assertEqual(report['decision'], 'rotate')
        self.assertTrue(report['recover_pinned'])
        self.assertFalse(report['model_mismatch'])

    def test_active_failover_allows_forced_and_emergency_rotation(self):
        self.set_failover()
        self.put_selection(OLD, FALLBACK)
        forced, _ = master.evaluate(OLD, force=True)
        self.assertEqual((forced['model_mismatch'], forced['decision'], forced['failover_active']), (False, 'rotate', True))
        self.add_run('r', 'running', STAMP)
        with patch.object(master.time, 'time', return_value=common.timestamp(STAMP) + 16 * 60):
            stalled, _ = master.evaluate(OLD)
        self.assertEqual((stalled['model_mismatch'], stalled['decision'], stalled['reason']),
                         (False, 'rotate', 'active run without progress for 15m'))
        with patch.object(master.time, 'time', return_value=common.timestamp(STAMP) + 12 * 3600 + 301):
            aged, _ = master.evaluate(OLD)
        self.assertEqual((aged['model_mismatch'], aged['decision'], aged['reason']), (False, 'rotate', '12h'))

    def test_active_failover_still_rejects_a_foreign_model(self):
        self.set_failover()
        self.put_selection(OLD, {**FALLBACK, 'model': 'model-c'})
        self.assertTrue(master.evaluate(OLD, force=True)[0]['model_mismatch'])
        self.set_failover(fallback=None)  # не принимаем неподтверждённую запасную модель
        self.put_selection(OLD, {**SELECTION, 'model': 'other'})
        self.assertTrue(master.evaluate(OLD, force=True)[0]['model_mismatch'])
        self.put_selection(OLD, FALLBACK)
        self.assertTrue(master.evaluate(OLD, force=True)[0]['model_mismatch'])

    def test_rotation_publishes_successor_on_fallback_and_keeps_pinned_model(self):
        self.set_failover()
        self.put_selection(OLD, FALLBACK)
        self.make_thread(NEW, FALLBACK)
        handoff = self.root / 'handoff.json'
        common.write_json(handoff, {})
        common.write_json(self.attempt, {'old': OLD, 'new': NEW, 'selection': FALLBACK, 'tasks': {}, 'handoff': str(handoff)})

        def reconcile(old, attempt, *args, **kwargs):
            attempt['replays'] = {}
            return []

        with patch.multiple(master, ensure_thread=lambda *_: None, prepare_handoff=lambda *_: handoff,
                            verify_provider=lambda *_: None, migrate_schedules=lambda *_: None, schedules=lambda: {},
                            verify_schedules=lambda *_: None, schedule_runs=lambda *_: [], other_receipts=lambda *_: {},
                            reconcile=reconcile, replay=lambda *_: None, finish_publication=lambda *_: None,
                            Outbox=lambda: self.box), redirect_stdout(io.StringIO()):
            self.assertEqual(master.rotate(OLD, force=True), 0)
        saved = common.read_json(self.config)
        self.assertEqual(saved['master_thread'], NEW)
        self.assertEqual(common.canonical(saved['master_model_selection']), common.canonical(SELECTION))

    def test_sync_same_provider_and_sync_before_creation(self):
        alternate = {**SELECTION, 'model': 'another-model'}
        self.set_failover(fallback=alternate)
        attempt = {'new': NEW, 'selection': SELECTION}
        with patch.object(master, 'dispatch') as dispatch, redirect_stdout(io.StringIO()):
            master.sync_selection(attempt, {'selection': alternate}, self.attempt)
            dispatch.assert_not_called()
            self.assertEqual(attempt['selection'], alternate)
            self.make_thread(NEW, alternate)
            master.sync_selection(attempt, {'selection': SELECTION}, self.attempt)
        self.assertEqual(dispatch.call_args.args[0], 'thread.model-selection.set')

    def test_sync_selection_follows_failover_and_rejects_unexplained_change(self):
        self.set_failover()
        self.make_thread(NEW, SELECTION)
        attempt = {'new': NEW, 'selection': SELECTION, 'booted': True, 'probe_at': 1}
        with patch.object(master, 'dispatch') as dispatch, redirect_stdout(io.StringIO()):
            master.sync_selection(attempt, {'selection': SELECTION}, self.attempt)
            dispatch.assert_not_called()
            master.sync_selection(attempt, {'selection': FALLBACK}, self.attempt)
        self.assertEqual(dispatch.call_args.args[0], 'provider.switch')
        self.assertNotIn('booted', attempt)
        self.assertEqual(attempt['probe'], 1)
        self.put_selection(NEW, FALLBACK)
        self.assertEqual(dispatch.call_args.args[1], NEW)
        self.assertEqual(dispatch.call_args.kwargs['modelSelection'], FALLBACK)
        self.assertEqual(attempt['selection'], FALLBACK)
        self.assertEqual(common.read_json(self.attempt)['selection'], FALLBACK)
        # failover вернул мастера на основную модель, пока шла ротация: преемника тоже возвращаем
        self.set_failover(active=False)
        with patch.object(master, 'dispatch') as dispatch, redirect_stdout(io.StringIO()):
            master.sync_selection(attempt, {'selection': SELECTION}, self.attempt)
        self.assertEqual(dispatch.call_args.kwargs['modelSelection'], SELECTION)
        # чужая модель без failover: по-прежнему ошибка
        with patch.object(master, 'dispatch') as dispatch, self.assertRaisesRegex(RuntimeError, 'selection changed'):
            master.sync_selection(attempt, {'selection': FALLBACK}, self.attempt)
        dispatch.assert_not_called()

    def test_prepare_handoff_writes_compact_md_with_probe_token_and_keeps_inherited_in_json(self):
        handoff = self.root / 'handoff' / f'{NEW}.json'
        attempt = {'old': OLD, 'new': NEW, 'selection': SELECTION, 'tasks': {}, 'handoff': str(handoff)}
        zombie = ('[mcp:launch:old · 2024-11-30T15:20:33+03:00]\n'
                  '## Завершено сегодня (30.11)\nЗомби-хвост от 30.11')
        fresh_md = ('# Сводка для нового мастера (собрана автоматически 07.12 12:00 UTC)\n\n'
                    '## Активный контекст владельца\n- **Тестовый проект**\n\n'
                    '## Исполнители, которые ещё работают\n- нет')
        calls = []

        def fake_memory(*args, content=None):
            calls.append(args[0])
            if args[0] == 'latest-summary':
                return zombie if len(args) > 1 and args[1] == OLD else ''
            return ''

        with patch.object(master, 'memory', side_effect=fake_memory), \
             patch('handoff_digest.build', side_effect=lambda _old, probe_token=None: (
                 f'{fresh_md.splitlines()[0]} [handoff:{probe_token}]\n' + '\n'.join(fresh_md.splitlines()[1:]))):
            result = master.prepare_handoff(OLD, attempt, self.attempt)

        self.assertEqual(result, handoff)
        md_file = handoff.with_suffix('.md')
        self.assertTrue(md_file.exists())
        md_text = md_file.read_text(encoding='utf-8')
        token = attempt['probe_token']
        self.assertIn(f'[handoff:{token}]', md_text.splitlines()[0])
        self.assertIn('Активный контекст владельца', md_text)
        self.assertNotIn('Зомби-хвост от 30.11', md_text)
        self.assertLessEqual(len(md_text.encode('utf-8')), 6000)
        saved_json = common.read_json(handoff)
        self.assertEqual(saved_json['inherited'], zombie)
        self.assertEqual(saved_json['md'], str(md_file))
        self.assertEqual(saved_json['probe_token'], token)

    def test_verify_provider_requires_probe_token_from_md_and_stays_silent_in_notify(self):
        import memory_context
        import notify
        handoff = self.root / f'{NEW}.json'
        md_file = handoff.with_suffix('.md')
        token = 'a1b2c3d4'
        md_file.write_text(f'# Сводка [handoff:{token}]\n## Активный контекст владельца\n', encoding='utf-8')
        common.write_json(handoff, {'md': str(md_file), 'probe_token': token})
        attempt = {'old': OLD, 'new': NEW, 'selection': SELECTION, 'handoff': str(handoff),
                   'handoff_md': str(md_file), 'probe_token': token}
        sent_prompts = []

        def fake_send(_thread, _check, prompt, model=None):
            sent_prompts.append(prompt)

        with patch.object(master, 'send_message', side_effect=fake_send):
            with self.assertRaisesRegex(RuntimeError, 'probe submitted'):
                master.verify_provider(attempt, self.attempt, handoff)

        self.assertEqual(len(sent_prompts), 1)
        prompt = sent_prompts[0]
        self.assertIn(str(md_file), prompt)
        self.assertNotIn(token, prompt)   # код не передаётся в промпте: модель обязана прочитать файл!

        # Голый [[ack]] без кода из файла не принимается
        check0 = f'{NEW}:probe:0'
        self.insert('INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)',
                    check0, NEW, 'run-bad', 'user', STAMP, json.dumps({'text': prompt}))
        self.insert('INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,NULL,?,1)',
                    'run-bad', NEW, 'completed', STAMP, '{}')
        self.insert('INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)',
                    'm-bad', NEW, 'run-bad', 'assistant', STAMP, json.dumps({'text': '[[ack]]'}))
        with self.assertRaisesRegex(RuntimeError, 'awaiting confirmation'):
            master.verify_provider(attempt, self.attempt, handoff)
        self.assertFalse(attempt.get('booted'))
        self.assertEqual(attempt['probe'], 1)

        # Точный [[ack:<token>]] принимается и полностью фильтруется notify + memory_context
        check1 = f'{NEW}:probe:1'
        self.insert('INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)',
                    check1, NEW, 'run-ok', 'user', STAMP, json.dumps({'text': prompt}))
        self.insert('INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,NULL,?,2)',
                    'run-ok', NEW, 'completed', STAMP, '{}')
        self.insert('INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)',
                    'm-ok', NEW, 'run-ok', 'assistant', STAMP, json.dumps({'text': f'[[ack:{token}]]'}))
        master.verify_provider(attempt, self.attempt, handoff)
        self.assertTrue(attempt['booted'])
        self.assertTrue(memory_context.is_context_noise('assistant', f'[[ack:{token}]]'))
        self.assertTrue(notify.is_ack_marker(f'[[ack:{token}]]'))
        self.assertTrue(bool(notify.ROTATION_INPUT.search(prompt[:400])))
        probe_event = {'runId': 'run-ok', 'threadId': NEW, 'status': 'completed', 'input': 'system',
                       'parentThreadId': None, 'completedAt': '2024-12-07T12:00:00Z', 'text': f'[[ack:{token}]]'}
        notif_cfg = {'delivery_allowlist': True, 'delivery_allowlist_since': '2024-11-10T06:30:00Z',
                     'master_telegram_only': True, 'exclude_thread_ids': [],
                     'service_finals_since': '2024-12-02T17:15:44Z'}
        with patch.object(notify, 'master_route', return_value=NEW):
            self.assertFalse(notify.accept(probe_event, notif_cfg, '2024-11-02T11:26:57Z', self.box))


class ScheduleTest(unittest.TestCase):
    def make(self, key, source=OLD, due='2099-01-01T00:00:00Z', kind='once'):
        return {'id': key, 'title': key, 'prompt': key, 'enabled': True,
                'schedule': {'type': kind}, 'projectId': 'p', 'threadId': source,
                'workspaceStrategy': {'type': 'root'}, 'modelSelection': SELECTION,
                'runtimeMode': 'full-access', 'interactionMode': 'default', 'createdBy': 'user',
                'creationSource': 'web', 'runCount': 0, 'nextRunAt': due, 'lastRunAt': None}

    def test_partial_move_resumes_without_duplicate_updates_and_checks_webhook(self):
        tasks = {'a': self.make('a'), 'b': self.make('b', due=None, kind='webhook')}
        attempt = {'new': NEW, 'tasks': {}}
        fail = True
        calls = []

        def upsert(method, payload):
            self.assertEqual(method, 'scheduledTasks.upsert')
            self.assertEqual(common.canonical(common.schedule_fields(payload)),
                             common.canonical(common.schedule_fields(tasks[payload['id']])))
            calls.append(payload['id'])
            if payload['id'] == 'b' and fail:
                raise RuntimeError('unavailable')
            tasks[payload['id']]['threadId'] = payload['threadId']

        with tempfile.TemporaryDirectory() as tmp, patch.object(common, 'rpc', side_effect=upsert), \
             patch.object(common, 'schedules', side_effect=lambda: tasks):
            path = Path(tmp) / 'attempt.json'
            with self.assertRaisesRegex(RuntimeError, 'unavailable'):
                common.migrate_schedules(attempt, path, [OLD])
            fail = False
            attempt = common.read_json(path)
            common.migrate_schedules(attempt, path, [OLD])
            self.assertEqual(calls, ['a', 'b', 'b'])
            self.assertEqual({t['threadId'] for t in tasks.values()}, {NEW})
            self.assertEqual(attempt['tasks']['a']['next'], tasks['a']['nextRunAt'])
            tasks['a']['prompt'] += ' replaced'
            with self.assertRaisesRegex(RuntimeError, 'schedule settings changed'):
                common.verify_schedules(tasks, [OLD], NEW, attempt['tasks'])

    def test_fired_one_off_is_accounted_for_without_rescheduling(self):
        before = self.make('once')
        after = {**before, 'runCount': 1, 'lastRunAt': before['nextRunAt'], 'nextRunAt': None}
        common.verify_schedules({'once': after}, [OLD], NEW, {'once': common.schedule_snapshot(before)})
        with self.assertRaisesRegex(RuntimeError, 'binding unverified'):
            common.verify_schedules({'once': {**after, 'runCount': 0}}, [OLD], NEW,
                                    {'once': common.schedule_snapshot(before)})


class BridgeCutoverTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.multiple(bridge, PENDING_FILE=self.root / 'pending.json',
                                         ROUTE_LOCK=self.root / 'master-route.lock'))
        self.enterContext(patch('bridge.Outbox', return_value=Outbox(self.root / 'outbox.sqlite')))
        self.enterContext(patch('bridge.Progress'))
        self.enterContext(patch('bridge.drop_status'))
        self.config = self.root / 'config.json'
        self.enterContext(patch.object(common, 'CONFIG', self.config))
        self.enterContext(patch.dict(bridge.tglib.CONFIG, {'flow_enabled': False}))
        common.write_json(self.config, {'master_thread': OLD})

    def entry(self, number):
        msg = {'chat': {'id': 22, 'type': 'private'}, 'message_id': number}
        key = f'22:{number}'
        bridge.persist_input(key, msg, 'text', prompt='[Telegram · private] text', received=number)
        return msg, key

    def test_input_arriving_during_cutover_uses_one_new_route(self):
        msg, key = self.entry(1)
        with patch('bridge.subprocess.run', return_value=subprocess.CompletedProcess(
                [], 0, json.dumps({'runId': 'new-r', 'delivery': 'queued'}), '')) as call:
            with common.lock(self.root / 'master-route.lock'):
                worker = threading.Thread(target=bridge.work, args=(msg, 'text', key, '[Telegram · private] text'))
                worker.start()
                common.write_json(self.config, {'master_thread': NEW})
                call.assert_not_called()
            worker.join(2)
        self.assertFalse(worker.is_alive())
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args.args[0][-2], NEW)
        self.assertEqual(bridge.load_pending()[key]['target_thread'], NEW)

    def test_receipt_timeout_frees_next_input_and_never_retries_first(self):
        msg1, key1 = self.entry(1)
        msg2, key2 = self.entry(2)
        replies = [subprocess.TimeoutExpired('t3', 25),
                   subprocess.CompletedProcess([], 0, json.dumps({'runId': 'ok', 'delivery': 'queued'}), '')]
        with patch('bridge.subprocess.run', side_effect=replies) as call:
            bridge.work(msg1, 'text', key1, '[Telegram · private] text')
            bridge.work(msg2, 'text', key2, '[Telegram · private] text')
            bridge.recover_pending()
        self.assertEqual(call.call_count, 2)
        self.assertEqual(call.call_args_list[0].kwargs['timeout'], 25)
        pending = bridge.load_pending()
        self.assertEqual(pending[key1]['stage'], 'receipt_unknown')
        self.assertEqual(pending[key2]['stage'], 'accepted')



class RoutinesCutoverTest(unittest.TestCase):
    make = ScheduleTest.make
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        path = master.ROOT / 'routines/rotate-routines.py'
        self.enterContext(patch.dict(os.environ, TOCHI_ROTATION_ROOT=str(master.ROOT)))
        self.enterContext(patch('sys.path', [str(path.parent), *os.sys.path]))
        spec = importlib.util.spec_from_file_location('rotate_routines', path)
        self.routines = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.routines)
        self.state = self.root / 'routines-state.json'
        self.attempt = self.root / 'routines-rotation-attempt.json'
        self.notify = self.root / 'notifications.json'
        self.config = self.root / 'config.json'
        for path, value in ((self.state, {'thread': OLD, 'threads': [OLD]}),
                            (self.notify, {'exclude_thread_ids': [OLD]}),
                            (self.config, {'master_thread': 'different', 'master_model_selection': SELECTION, 'tg_send_allowed_threads': [OLD]})):
            common.write_json(path, value)
        self.enterContext(patch.multiple(self.routines, STATE=self.state, ATTEMPT=self.attempt,
                                         CONFIG=self.config, NOTIFY_CFG=self.notify, CONFIG_LOCK=self.root / 'cfg.lock'))
        self.enterContext(patch.object(self.routines, 'schedule_runs', return_value=[]))
        self.enterContext(patch.object(self.routines, 'facts',
                                       side_effect=lambda: (common.read_json(self.state), {}, 2)))

    def test_missing_routines_skips_without_touching_t3(self):
        self.state.unlink()
        with redirect_stdout(io.StringIO()), patch.object(self.routines, 'facts') as facts:
            self.routines.rotate(datetime.now(), False)
            self.routines.rotate(datetime.now(), True)
        facts.assert_not_called()
        self.assertFalse(self.attempt.exists())

    def test_model_comes_from_routine_then_master_then_current_thread(self):
        model = self.routines.routine_model
        cfg = {'master_model_selection': SELECTION, 'routines_model_selection': FALLBACK}
        self.assertEqual(model(config=cfg, current=SELECTION)[2], FALLBACK)
        del cfg['routines_model_selection']
        self.assertEqual(model(config=cfg, current=FALLBACK)[2], SELECTION)
        self.assertEqual(model(config={}, current=SELECTION)[2], SELECTION)
        with self.assertRaisesRegex(RuntimeError, 'provider and model'):
            model(config={})

    def test_resume_partial_move_and_publish_after_verification(self):
        self.tasks = {'a': self.make('a'), 'b': self.make('b')}
        failed = True
        calls = []

        def create(attempt, _info, _title):
            self.assertIn(attempt['new'], common.read_json(self.notify)['exclude_thread_ids'])
            self.assertEqual(common.read_json(self.state)['thread'], OLD)

        def move(method, payload):
            self.assertEqual(method, 'scheduledTasks.upsert')
            calls.append(payload['id'])
            self.assertEqual(common.read_json(self.state)['thread'], OLD)
            if payload['id'] == 'b' and failed:
                raise RuntimeError('partial transfer')
            self.tasks[payload['id']]['threadId'] = payload['threadId']

        when = datetime.fromisoformat('2024-11-29T17:40:00+03:00')
        with patch.object(self.routines, 'ensure_thread', side_effect=create) as ensure, \
             patch.object(self.routines, 'schedules', return_value=self.tasks), \
             patch.object(common, 'schedules', return_value=self.tasks), \
             patch.object(common, 'rpc', side_effect=move), redirect_stdout(io.StringIO()):
            with self.assertRaisesRegex(RuntimeError, 'partial transfer'):
                self.routines.rotate(when, False)
            candidate = common.read_json(self.attempt)['new']
            self.assertEqual(common.read_json(self.config)['tg_send_allowed_threads'], [OLD])
            self.assertEqual(common.read_json(self.state)['thread'], OLD)
            failed = False
            self.routines.rotate(when, False)
        self.assertEqual(calls, ['a', 'b', 'b'])
        self.assertEqual([c.args[0]['new'] for c in ensure.call_args_list], [candidate, candidate])
        self.assertEqual(common.read_json(self.config)['tg_send_allowed_threads'], [candidate])
        self.assertEqual(common.read_json(self.state)['thread'], candidate)
        self.assertFalse(self.attempt.exists())

    def test_interrupted_publish_has_one_commit_point(self):
        new = 'routines:successor'
        attempt = {'old': OLD, 'new': new, 'sources': [OLD], 'tasks': {}, 'at': 'now'}
        common.write_json(self.notify, {'exclude_thread_ids': [OLD, new]})
        common.write_json(self.attempt, attempt)
        tg_spec = importlib.util.spec_from_loader('test_tg_guard',
                     importlib.machinery.SourceFileLoader('test_tg_guard', str(master.ROOT / 'tg-send')))
        tg = importlib.util.module_from_spec(tg_spec)
        tg_spec.loader.exec_module(tg)

        def fail_before_commit(path, payload):
            if path == self.state:
                raise OSError('state replace failed')
            common.write_json(path, payload)

        with patch.object(self.routines, 'schedules', return_value={}):
            with patch.object(self.routines, 'write_json', side_effect=fail_before_commit):
                with self.assertRaisesRegex(OSError, 'replace failed'):
                    self.routines.publish(attempt)
            with patch.dict(tg.tglib.CONFIG, {**common.read_json(self.config), 'routines_state_file': str(self.state)}):
                self.assertIn(OLD, tg.allowed_threads())
                self.assertNotIn(new, tg.allowed_threads())
            self.routines.publish(attempt)
            with patch.dict(tg.tglib.CONFIG, {**common.read_json(self.config), 'routines_state_file': str(self.state)}):
                self.assertNotIn(OLD, tg.allowed_threads())
                self.assertIn(new, tg.allowed_threads())


if __name__ == '__main__':
    unittest.main()
