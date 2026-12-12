import test_support  # Install offline boundaries before application imports.
"""TTS не задерживает durable input/Whisper; кэш сериализован отдельно."""
import subprocess
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import bridge


class TTSConcurrencyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        for name, value in [('TTS_CACHE', Path(self.tmp.name) / 'cache'),
                            ('PENDING_FILE', Path(self.tmp.name) / 'pending.json')]:
            p = patch.object(bridge, name, value)
            p.start()
            self.addCleanup(p.stop)

    @staticmethod
    def output(args, **kw):
        Path(args[-2]).write_bytes(b'ogg')
        return subprocess.CompletedProcess(args, 0, '', '')

    def test_parallel_same_text_synthesizes_once(self):
        with patch('bridge.subprocess.run', side_effect=self.output) as run:
            with ThreadPoolExecutor(max_workers=8) as pool:
                paths = list(pool.map(bridge.synthesize, ['Один текст'] * 8))
            self.assertEqual(len(set(paths)), 1)
            self.assertEqual(run.call_count, 1)
            self.assertFalse(list(bridge.TTS_CACHE.glob('*.tmp.ogg')))

    def test_cache_separates_engine_and_speaker(self):
        with patch('bridge.subprocess.run', side_effect=self.output) as run:
            a = bridge.synthesize('Текст')
            with patch.object(bridge, 'TTS_ENGINE', 'other'):
                b = bridge.synthesize('Текст')
            with patch.object(bridge, 'TTS_SPEAKER', 'other'):
                c = bridge.synthesize('Текст')
            self.assertEqual(len({a, b, c}), 3)
            self.assertEqual(run.call_count, 3)

    def test_blocked_tts_does_not_block_input_or_whisper(self):
        started, release = threading.Event(), threading.Event()
        def run(args, **kw):
            if args == bridge.TRANSCRIBE + ['voice.oga']:
                return subprocess.CompletedProcess(args, 0, 'Распознано', '')
            started.set()
            if not release.wait(5):
                raise RuntimeError('test timed out')
            return self.output(args, **kw)
        with patch('bridge.subprocess.run', side_effect=run):
            with ThreadPoolExecutor(max_workers=2) as pool:
                tts = pool.submit(bridge.synthesize, 'Долгая озвучка')
                try:
                    self.assertTrue(started.wait(2))
                    def new_input():
                        self.assertTrue(bridge.persist_input('new', {'chat': {'id': 1}, 'message_id': 1}, 'Новый вход'))
                        return bridge.transcribe('voice.oga')
                    self.assertEqual(pool.submit(new_input).result(timeout=2), 'Распознано')
                    self.assertEqual(bridge.load_pending()['new']['stage'], 'preparing')
                finally:
                    release.set()
                tts.result(timeout=2)

    def test_timeout_removes_partial_and_allows_retry(self):
        def timeout(args, **kw):
            Path(args[-2]).write_bytes(b'partial')
            raise subprocess.TimeoutExpired(args, 1)
        with patch('bridge.subprocess.run', side_effect=timeout):
            with self.assertRaises(subprocess.TimeoutExpired):
                bridge.synthesize('Текст')
        self.assertFalse(list(bridge.TTS_CACHE.iterdir()))
        with patch('bridge.subprocess.run', side_effect=self.output):
            self.assertTrue(bridge.synthesize('Текст').exists())

    def test_runtime_limits_and_limit_not_reduced(self):
        with patch('bridge.subprocess.run', side_effect=self.output) as run:
            bridge.synthesize('Текст')
            kw = run.call_args.kwargs
            self.assertEqual(kw['timeout'], 2700)
            for key in ['TTS_THREADS', 'OMP_NUM_THREADS', 'MKL_NUM_THREADS', 'OPENBLAS_NUM_THREADS']:
                self.assertEqual(kw['env'][key], '4')
            self.assertEqual(kw['env']['HF_HUB_OFFLINE'], '1')
            self.assertEqual(kw['env']['TRANSFORMERS_OFFLINE'], '1')
        self.assertEqual(bridge.TTS_MAX_CHARS, 3000)
        self.assertGreaterEqual(len(bridge.speech_text('А' * 3000)), 3000)
