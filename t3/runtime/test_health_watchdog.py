import test_support
import io
import json
import os
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import Mock, patch

import health_watchdog as hw
import watchdog
from model_failover import iso

NOW = 1_750_000_000


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.state = self.root / 'health.json'
        self.enterContext(patch.object(hw, 'STATE', self.state))
        self.enterContext(patch.object(os, 'geteuid', return_value=1000))

    def test_systemd_is_read_only_and_checks_timer(self):
        command = Mock(return_value='\n\n'.join(
            f'Id={unit}\nActiveState=active\nNRestarts=3' for unit in hw.SERVICES
        ))
        units = hw.systemd_units(command)
        self.assertEqual(command.call_args.args[:2], ('systemctl', 'show'))
        results, counts = hw.check_services(units, {})
        self.assertTrue(all(result.ok for result in results))
        units['tochi-notify.service']['NRestarts'] = '6'
        units['tochi-bridge.service']['ActiveState'] = 'failed'
        units['tochi-rotate.service'] = {'Result': 'timeout'}
        results, _ = hw.check_services(units, counts)
        self.assertEqual([r.label for r in results if not r.ok],
                         ['tochi-notify.service', 'tochi-bridge.service', 'tochi-rotate.timer'])

    def test_no_network_beyond_mocked_loopback(self):
        with patch.object(hw.http.client, 'HTTPConnection') as conn:
            conn.return_value.getresponse.return_value.status = 200
            conn.return_value.getresponse.return_value.read.return_value = b'{"orchestrationProtocolVersion":2}'
            self.assertTrue(hw.check_t3().ok)
            conn.assert_called_once_with('127.0.0.1', 3774, timeout=5)
            conn.return_value.getresponse.return_value.status = 503
            self.assertFalse(hw.check_t3().ok)
            conn.return_value.request.side_effect = ConnectionRefusedError()
            self.assertFalse(hw.check_t3().ok)
            self.assertEqual(conn.return_value.close.call_count, 3)

    def test_nonexistent_db_not_created(self):
        path = self.root / 'missing'
        self.assertFalse(hw.check_receipts(NOW, path).ok)
        self.assertFalse(hw.check_master({'master_thread': 'm'}, NOW, path)[0].ok)
        self.assertFalse(path.exists())
        self.assertTrue(hw.check_failover(NOW, path).ok)

    def test_old_receipts_need_manual_review(self):
        path = self.root / 'delivery.sqlite'
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.execute('CREATE TABLE deliveries (status TEXT, updated REAL)')
            db.executemany('INSERT INTO deliveries VALUES (?, ?)', [('manual_review', NOW), ('sent', 1)])
        self.assertTrue(hw.check_receipts(NOW + 1799, path).ok)
        self.assertFalse(hw.check_receipts(NOW + 1800, path).ok)

    def test_failover_timeout(self):
        self.state.write_text(json.dumps({'active': True, 'since': NOW}))
        self.assertTrue(hw.check_failover(NOW + 7199, self.state).ok)
        self.assertFalse(hw.check_failover(NOW + 7200, self.state).ok)
        self.assertTrue(hw.check_failover(NOW + 7200, self.state, {'model_failover': {'enabled': False}}).ok)

    def test_long_running_turn_and_old_thread(self):
        path = self.root / 't3.sqlite'
        config = {'master_thread': 'm'}
        with closing(sqlite3.connect(path, isolation_level=None)) as db:
            db.executescript("""
                CREATE TABLE orchestration_v2_projection_threads (
                  thread_id TEXT, created_at TEXT, archived_at TEXT, deleted_at TEXT);
                CREATE TABLE orchestration_v2_projection_runs (
                  thread_id TEXT, status TEXT, ordinal INTEGER, payload_json TEXT, requested_at TEXT);
            """)
            db.execute('INSERT INTO orchestration_v2_projection_threads VALUES (?, ?, NULL, NULL)', ('m', iso(NOW)))
            db.execute('INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?, ?)',
                       ('m', 'running', 1, json.dumps({'startedAt': iso(NOW)}), iso(NOW - 1800)))
            self.assertTrue(all(r.ok for r in hw.check_master(config, NOW + 300, path)))
            db.execute('INSERT INTO orchestration_v2_projection_runs VALUES (?, ?, ?, ?, ?)',
                       ('m', 'queued', 2, '{}', iso(NOW + 1)))
        bad = lambda at: {r.key for r in hw.check_master(config, at, path) if not r.ok}
        self.assertEqual(bad(NOW + 300), {'master:turn'})
        self.assertEqual(bad(NOW + 54000), {'master:age', 'master:turn'})

    def test_disk_and_swap(self):
        stats = SimpleNamespace(f_blocks=100, f_bavail=14, f_favail=9, f_files=100)
        self.assertFalse(any(r.ok for r in hw.check_disk(stats)))
        stats.f_bavail, stats.f_files = 15, 0
        self.assertTrue(all(r.ok for r in hw.check_disk(stats)))
        self.assertTrue(hw.check_swap('SwapTotal: 0 kB').ok)
        self.assertFalse(hw.check_swap('SwapTotal: 100 kB\nSwapFree: 12 kB').ok)

    def test_repeat_suppression_and_recovery(self):
        bad, good = hw.fail('probe', 'test', 'failed', 2), hw.ok('probe', 'test')
        message, state, _ = hw.decide([bad], {}, NOW)
        self.assertIsNone(message)
        message, state, unsent = hw.decide([bad], state, NOW + 120)
        self.assertIsNotNone(message)
        self.assertIsNotNone(hw.decide([bad], unsent, NOW + 240)[0])
        self.assertIsNone(hw.decide([bad], state, NOW + 240)[0])
        self.assertIsNotNone(hw.decide([bad], state, NOW + 120 + hw.COOLDOWN)[0])
        message, state, _ = hw.decide([good], state, NOW + 240)
        self.assertIsNone(message)
        self.assertIsNotNone(hw.decide([good], state, NOW + 360)[0])

    def test_failed_alert_is_retried(self):
        collect = ([hw.fail('disk', 'disk', 'full')], {})
        with patch.object(hw, 'collect', return_value=collect), patch.object(hw, 'send', side_effect=[False, True]) as send:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(hw.run(False, NOW), 1)
                self.assertEqual(hw.run(False, NOW + 60), 0)
                self.assertEqual(hw.run(False, NOW + 120), 0)
            self.assertEqual(send.call_count, 2)
        self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)

    def test_health_dry_run_without_writes_or_send(self):
        with patch.object(hw, 'collect', return_value=([hw.fail('a', 'b', 'c')], {})), patch.object(hw, 'send') as send:
            with redirect_stdout(io.StringIO()):
                self.assertEqual(hw.main(['--dry-run']), 0)
            send.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), [])

    def test_heartbeat_cooldown(self):
        beat = self.root / 'getupdates.heartbeat'
        beat.touch()
        os.utime(beat, (NOW, NOW))
        with patch.object(watchdog.subprocess, 'run') as send:
            self.assertFalse(watchdog.check(self.root, NOW + 120))
            self.assertTrue(watchdog.check(self.root, NOW + 121))
            self.assertFalse(watchdog.check(self.root, NOW + 1800))
            self.assertTrue(watchdog.check(self.root, NOW + 1921))
            self.assertEqual(send.call_count, 2)
            self.assertEqual(send.call_args.kwargs['env']['TG_SEND_ORIGIN'], 'service')

    def test_failed_watchdog_send_does_not_lock_out_retry(self):
        self.assertTrue(watchdog.check(self.root, NOW, dry_run=True))
        self.assertEqual(list(self.root.iterdir()), [])
        with patch.object(watchdog.subprocess, 'run', side_effect=OSError), self.assertRaises(OSError):
            watchdog.check(self.root, NOW)
        self.assertFalse((self.root / 'watchdog.alert').exists())


if __name__ == '__main__':
    unittest.main()
