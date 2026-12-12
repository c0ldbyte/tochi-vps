import test_support  # noqa: F401  Install offline boundaries before application imports.
import contextlib
import importlib.machinery
import importlib.util
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import stage

ROOT = Path(__file__).resolve().parent


class StageChannelTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_roundtrip_and_overwrite(self):
        stage.write_stage('t1', 'читаю код', directory=self.dir, now=1000)
        self.assertEqual(stage.read_stage('t1', directory=self.dir, now=1001), 'читаю код')
        stage.write_stage('t1', 'жду делегата', sender='w', directory=self.dir, now=1002)
        self.assertEqual(stage.read_stage('t1', directory=self.dir, now=1003), 'жду делегата')
        self.assertEqual(stage.read_stage('other', directory=self.dir, now=1003), None)
        self.assertEqual([p.name for p in self.dir.iterdir()], ['t1.json'])  # tmp-файлов не остаётся

    def test_ttl_and_since(self):
        stage.write_stage('t1', 'этап', directory=self.dir, now=1000)
        self.assertIsNone(stage.read_stage('t1', directory=self.dir, now=1000 + stage.STAGE_TTL + 1))
        self.assertIsNone(stage.read_stage('t1', since=1001, directory=self.dir, now=1002))
        self.assertEqual(stage.read_stage('t1', since=1000, directory=self.dir, now=1002), 'этап')

    def test_clear_and_empty(self):
        stage.write_stage('t1', 'этап', directory=self.dir, now=1)
        self.assertEqual(stage.write_stage('t1', '  ', directory=self.dir), '')
        self.assertIsNone(stage.read_stage('t1', directory=self.dir, now=2))
        self.assertEqual(stage.write_stage('t1', '', directory=self.dir), '')  # повторное стирание не падает

    def test_sanitize_length_and_secrets(self):
        line = stage.clean('**чит**аю\n`код`\x00\x07 ' + 'я' * 300)
        self.assertNotIn('\n', line)
        self.assertNotIn('*', line)
        self.assertLessEqual(len(line), stage.STAGE_LIMIT)
        masked = stage.clean('url https://api.telegram.org/bot' + '1' * 8 + ':ABCdef' + 'x'*32 + '/x')
        self.assertNotIn('ABCdef', masked)

    def test_corrupt_file_is_ignored(self):
        (self.dir / 't1.json').write_text('{oops')
        self.assertIsNone(stage.read_stage('t1', directory=self.dir))
        (self.dir / 't1.json').write_text(json.dumps({'text': 'x'}))  # нет ts
        self.assertIsNone(stage.read_stage('t1', directory=self.dir))

    def test_thread_id_cannot_escape_directory(self):
        path = stage._path('../../etc/passwd', self.dir)
        self.assertEqual(path.parent, self.dir)

    def test_cli_writes_for_given_thread_and_clears(self):
        loader = importlib.machinery.SourceFileLoader('tg_stage_cli', str(ROOT / 'tg-stage'))
        cli = importlib.util.module_from_spec(importlib.util.spec_from_loader('tg_stage_cli', loader))
        loader.exec_module(cli)
        out = io.StringIO()
        with patch.object(stage, 'STAGE_DIR', self.dir), patch.object(sys, 'argv', ['tg-stage', '--thread', 'tX', 'читаю', 'код']), \
             contextlib.redirect_stdout(out):
            self.assertEqual(cli.main(), 0)
        self.assertEqual(out.getvalue().strip(), 'читаю код')
        self.assertEqual(stage.read_stage('tX', directory=self.dir), 'читаю код')
        with patch.object(stage, 'STAGE_DIR', self.dir), patch.object(sys, 'argv', ['tg-stage', '--thread', 'tX', '--clear']), \
             contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(), 0)
        self.assertIsNone(stage.read_stage('tX', directory=self.dir))

    def test_cli_swallows_write_errors(self):
        loader = importlib.machinery.SourceFileLoader('tg_stage_cli2', str(ROOT / 'tg-stage'))
        cli = importlib.util.module_from_spec(importlib.util.spec_from_loader('tg_stage_cli2', loader))
        loader.exec_module(cli)
        with patch.object(stage, 'write_stage', side_effect=OSError('disk')), \
             patch.object(sys, 'argv', ['tg-stage', '--thread', 'tX', 'x']), contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(), 0)


if __name__ == '__main__':
    unittest.main()
