"""All RPC calls are mocked. The state and T3 projections use a temporary directory."""
import test_support
import importlib.util
import json
import os
import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import model_failover as mf
import rotation_common as common

spec = importlib.util.spec_from_file_location('budget', Path(__file__).with_name('model-budget.py'))
budget = importlib.util.module_from_spec(spec)
spec.loader.exec_module(budget)

NOW = 1_750_000_000
PRIMARY = {'instanceId': 'local', 'model': 'first', 'options': []}
BACKUP = {'instanceId': 'second', 'model': 'reserve', 'options': []}
CONFIG = {'master_thread': 'master', 'master_model_selection': PRIMARY,
          'model_failover': {'enabled': True, 'fallback': BACKUP}}


class FailoverTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.path = root / 't3.sqlite'
        self.enterContext(patch.object(common, 'T3_DB', self.path))
        self.enterContext(patch.multiple(mf, CONFIG=root / 'config.json', STATE=root / 'state.json',
                                         LOCK=root / 'job.lock', CONFIG_LOCK=root / 'config.lock', ROUTE_LOCK=root / 'route.lock'))
        self.enterContext(patch.object(os, 'geteuid', return_value=1000))
        self.rpc = self.enterContext(patch.object(mf, 'dispatch', side_effect=self.dispatch))
        self.tell = self.enterContext(patch.object(mf, 'tell'))
        self.db = self.enterContext(closing(sqlite3.connect(self.path, isolation_level=None)))
        self.db.executescript("""
            CREATE TABLE orchestration_v2_projection_threads (
              thread_id TEXT PRIMARY KEY, payload_json TEXT, archived_at TEXT, deleted_at TEXT);
            CREATE TABLE orchestration_v2_projection_runs (
              run_id TEXT, thread_id TEXT, ordinal INTEGER, status TEXT, requested_at TEXT, completed_at TEXT);
            CREATE TABLE orchestration_v2_projection_turn_items (run_id TEXT, type TEXT, payload_json TEXT);
        """)
        self.select(PRIMARY)
        common.write_json(mf.CONFIG, CONFIG)

    def select(self, selection):
        selection = dict(selection)
        if selection.get('options') == []:
            selection.pop('options')
        self.db.execute('INSERT OR REPLACE INTO orchestration_v2_projection_threads VALUES (?,?,NULL,NULL)',
                        ('master', json.dumps({'modelSelection': selection, 'projectId': 'test-project'})))

    def dispatch(self, kind, thread, key, **fields):
        if kind in ('thread.model-selection.set', 'provider.switch'):
            self.assertEqual(thread, 'master')
            self.select(fields['modelSelection'])
        else:
            self.assertTrue(thread.startswith('failover-probe:'))

    def add_run(self, name, status='failed', failure=None, at=NOW, thread='master'):
        at = mf.iso(at)
        self.db.execute('INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?,?)',
                        (name, thread, 1, status, at, at if status in mf.TERMINAL else None))
        if status == 'failed':
            self.db.execute('INSERT INTO orchestration_v2_projection_turn_items VALUES (?, ?, ?)',
                            (name, 'error', json.dumps({'failure': failure or {'code': 429}})))

    def enter(self):
        self.add_run('f1')
        self.add_run('f2')
        self.assertEqual(mf.tick(NOW), 'enter')
        self.assertTrue(common.read_json(mf.STATE)['active'])

    def test_opt_in_must_be_explicit(self):
        for policy in (None, {}, {'enabled': 'true'}, {'enabled': False, 'fallback': BACKUP}):
            common.write_json(mf.CONFIG, {**CONFIG, 'model_failover': policy})
            with patch.object(mf, 'projection', side_effect=AssertionError):
                self.assertEqual(mf.tick(NOW), 'disabled')
            self.assertFalse(mf.LOCK.exists())
        self.rpc.assert_not_called()

    def test_invalid_settings_refuse_to_switch(self):
        for model in (None, {}, PRIMARY, {**BACKUP, 'instanceId': ''}, {**BACKUP, 'options': {}}):
            policy = {'enabled': True, 'fallback': model}
            with self.assertRaises(ValueError):
                mf.settings({**CONFIG, 'model_failover': policy})

    def test_configure_does_not_change_model_or_thread(self):
        self.assertEqual(mf.configure(None), 'disabled')
        self.assertEqual(mf.tick(NOW), 'disabled')
        self.assertEqual(mf.configure(['second', 'reserve']), 'enabled')
        self.assertEqual(common.read_json(mf.CONFIG), CONFIG)
        with self.assertRaises(ValueError):
            mf.configure(['local', 'first'])
        self.assertEqual(common.read_json(mf.CONFIG), CONFIG)
        self.rpc.assert_not_called()
        self.tell.assert_not_called()

    def test_root_refused(self):
        with patch.object(os, 'geteuid', return_value=0), self.assertRaises(PermissionError):
            mf.tick(NOW)
        self.rpc.assert_not_called()

    def test_dry_run_has_no_effects(self):
        self.add_run('f1')
        self.add_run('f2')
        self.assertEqual(mf.tick(NOW, dry_run=True), 'enter')
        self.assertFalse(mf.STATE.exists())
        self.assertFalse(mf.LOCK.exists())
        self.rpc.assert_not_called()
        self.tell.assert_not_called()

    def test_provider_errors_only_and_one_per_run(self):
        self.add_run('regular', failure={'message': 'invalid argument'})
        self.add_run('old', at=NOW - 601)
        self.add_run('new', failure={'message': 'HTTP 503'})
        self.db.execute("INSERT INTO orchestration_v2_projection_turn_items SELECT * "
                        "FROM orchestration_v2_projection_turn_items WHERE run_id='new'")
        self.assertEqual(mf.tick(NOW), 'idle')
        self.rpc.assert_not_called()
        self.add_run('usage', failure={'class': 'usage_limit'})
        self.assertEqual(mf.tick(NOW), 'enter')
        self.assertEqual(self.rpc.call_args.args[0], 'provider.switch')
        self.assertEqual(self.rpc.call_count, 1)
        self.assertEqual(common.read_json(mf.CONFIG), CONFIG)

    def test_same_provider_uses_selection_command(self):
        backup = {**BACKUP, 'instanceId': PRIMARY['instanceId']}
        common.write_json(mf.CONFIG, {**CONFIG, 'model_failover': {'enabled': True, 'fallback': backup}})
        self.enter()
        self.assertEqual(self.rpc.call_args.args[0], 'thread.model-selection.set')

    def test_waits_for_active_and_queued_work(self):
        self.add_run('first')
        self.add_run('second')
        for status in ('running', 'queued', 'waiting', 'starting'):
            self.add_run(status, status)
            self.assertEqual(mf.tick(NOW), 'busy')
            self.db.execute('DELETE FROM orchestration_v2_projection_runs WHERE status=?', (status,))
        self.rpc.assert_not_called()

    def test_locked_route(self):
        self.add_run('f1')
        self.add_run('f2')
        with common.lock(mf.ROUTE_LOCK):
            self.assertEqual(mf.tick(NOW), 'locked')
        self.rpc.assert_not_called()
        self.assertFalse(mf.STATE.exists())

    def test_rechecks_route_before_dispatch(self):
        self.add_run('f1')
        self.add_run('f2')
        with patch.object(mf, 'read_json', side_effect=[CONFIG, {}, {**CONFIG, 'master_thread': 'new'}]):
            self.assertEqual(mf.tick(NOW), 'deferred')
        self.rpc.assert_not_called()

    def test_unverified_switch_does_not_claim_success(self):
        self.add_run('f1')
        self.add_run('f2')
        self.rpc.side_effect = None
        with self.assertRaises(RuntimeError):
            mf.tick(NOW)
        self.assertFalse(mf.STATE.exists())
        self.tell.assert_not_called()

    def test_manual_selection_precedes_automation(self):
        self.enter()
        self.select({'instanceId': 'other', 'model': 'manual'})
        self.assertEqual(mf.tick(NOW + 60), 'release')
        self.assertEqual(mf.tick(NOW + 120), 'manual')
        self.assertEqual(self.rpc.call_count, 1)
        self.assertFalse(common.read_json(mf.STATE)['active'])

    def test_quota_delay_limits(self):
        self.assertEqual(mf.reset_time({'message': 'Reset in 1.5 hours'}, NOW), NOW + 5400)
        self.assertEqual(mf.reset_time({'resetAt': mf.iso(NOW + 500)}), NOW + 500)
        self.assertEqual(mf.hold_until([{'reset': NOW + 86400}], NOW), NOW + 6 * 3600)
        self.add_run('f1', failure={'class': 'usage_limit', 'message': 'reset in 30 minutes'})
        self.add_run('f2')
        self.assertEqual(mf.tick(NOW), 'enter')
        self.assertEqual(mf.tick(NOW + 1800), 'active')
        self.assertEqual(mf.tick(NOW + 1860), 'probe')

    def test_three_successful_probes_return_only_while_idle(self):
        self.enter()
        at = NOW
        for i in range(3):
            self.assertEqual(mf.tick(at + 599), 'active')
            at += 600
            self.assertEqual(mf.tick(at), 'probe')
            self.assertEqual(self.rpc.call_args.kwargs['text'], mf.PROBE_PROMPT)
            self.assertEqual(mf.tick(at + 1), 'pending')
            thread = common.read_json(mf.STATE)['probe']['thread']
            self.add_run(f'probe-{i}', 'completed', at=at, thread=thread)
            at += 60
            self.assertEqual(mf.tick(at), 'finish')
            self.assertEqual(self.rpc.call_args.args[0], 'thread.archive')
        self.add_run('still-busy', 'running', at=at)
        self.assertEqual(mf.tick(at + 60), 'busy')
        self.db.execute("UPDATE orchestration_v2_projection_runs SET status='completed' WHERE run_id='still-busy'")
        self.assertEqual(mf.tick(at + 120), 'return')
        self.assertEqual(self.rpc.call_args.kwargs['modelSelection'], PRIMARY)
        self.assertEqual(self.tell.call_count, 2)
        self.assertFalse(common.read_json(mf.STATE)['active'])

    def test_probe_timeout_and_backoff(self):
        self.enter()
        self.assertEqual(mf.tick(NOW + 600), 'probe')
        thread = common.read_json(mf.STATE)['probe']['thread']
        self.add_run('probe-1', 'running', at=NOW + 600, thread=thread)
        self.assertEqual(mf.tick(NOW + 900), 'finish')
        self.assertEqual(self.rpc.call_args_list[-2].args[:2], ('run.interrupt', thread))
        self.assertEqual(mf.tick(NOW + 2099), 'active')
        self.assertEqual(mf.tick(NOW + 2100), 'probe')
        thread = common.read_json(mf.STATE)['probe']['thread']
        self.add_run('probe-2', 'failed', at=NOW + 2100, thread=thread)
        self.assertEqual(mf.tick(NOW + 2160), 'finish')
        self.assertEqual(mf.tick(NOW + 3959), 'active')
        self.assertEqual(mf.tick(NOW + 3960), 'probe')


class BudgetTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.now = datetime.fromtimestamp(NOW, timezone.utc)

    def test_tokens_and_missing_db(self):
        path = self.root / 'state.sqlite'
        self.assertEqual(budget.tokens_24h(self.now, set(), path), {})
        self.assertFalse(path.exists())
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.execute('CREATE TABLE orchestration_v2_projection_provider_turns '
                       '(started_at TEXT, completed_at TEXT, payload_json TEXT)')
            for age in (60, 86401):
                data = {'model': 'demo', 'turnTokenUsage': {'inputTokens': 10, 'cachedInputTokens': 4, 'outputTokens': 3}}
                db.execute('INSERT INTO orchestration_v2_projection_provider_turns VALUES (?, NULL, ?)',
                           (mf.iso(NOW - age), json.dumps(data)))
        self.assertEqual(budget.tokens_24h(self.now, set(), path),
                         {'demo': {'turns': 1, 'input': 10, 'cached': 4, 'output': 3}})

    def test_claude_windows_and_local_timestamp(self):
        limits = {'seven_day': {'utilization': 0.45, 'resetsAt': NOW - 10}}
        event = {'event': {'payload': {'type': 'rate_limit_event', 'rate_limit_info': {'unifiedWindows': limits}}}}
        (self.root / 'events.test').write_text(f'[{mf.iso(NOW - 60)}] {json.dumps(event)}')
        values = budget.claude_limits(self.now, set(), self.root)
        self.assertTrue(values['seven_day']['stale'])
        self.assertIn('45%', budget.limits_text(values))

    def test_codex_quota_and_empty_logs(self):
        self.assertEqual(budget.codex_usage(self.now, set(), self.root), {})
        path = self.root / 'a/b/c'
        path.mkdir(parents=True)
        window = {'used_percent': 7, 'window_minutes': 10080, 'resets_at': NOW + 60}
        row = {'timestamp': mf.iso(NOW), 'payload': {'rate_limits': {'secondary': window}}}
        (path / 'example.jsonl').write_text(json.dumps(row))
        self.assertFalse(budget.codex_usage(self.now, set(), self.root)['seven_day']['stale'])


if __name__ == '__main__':
    unittest.main()
