import test_support  # Install offline boundaries before application imports.
import importlib.machinery
import importlib.util
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import actions
import tglib

loader = importlib.machinery.SourceFileLoader('tgsend', str(Path(__file__).resolve().parent / 'tg-send'))
tgsend = importlib.util.module_from_spec(importlib.util.spec_from_loader('tgsend', loader))
loader.exec_module(tgsend)

CONFIG = {'tg_send_guard': True, 'master_thread': 'mcp:master', 'tg_send_allowed_threads': ['mcp:routines']}


class ReceiptTests(unittest.TestCase):
    def test_same_request_is_reused_without_flow_routing(self):
        import flow_store
        with tempfile.TemporaryDirectory() as tmp:
            store = flow_store.FlowStore(Path(tmp) / "delivery.sqlite")
            response = {"ok": True, "result": {"message_id": 4, "chat": {"id": 1}}}
            with patch.dict(tglib.CONFIG, {"flow_enabled": False}), patch.object(
                    flow_store, "FlowStore", return_value=store), patch.object(
                    tglib, "_raw_request", return_value=response) as send:
                for _ in range(2):
                    with flow_store.provenance({"sender_thread": None}, "mail-check"):
                        result = tglib._request("sendMessage", {"chat_id": 1, "text": "test"})
                        self.assertEqual(result, response)
                self.assertEqual(send.call_count, 1)


class SenderGuardTests(unittest.TestCase):
    def check(self, thread, chat=None, config=CONFIG, in_t3=False):
        with patch.dict(tglib.CONFIG, config, clear=False), \
             patch.object(tgsend, 'in_t3_context', return_value=in_t3):
            tgsend.check_sender(thread, tglib.OWNER_ID if chat is None else chat)

    def test_worker_is_blocked_from_owner_private_chat(self):
        for thread in ('mcp:launch:abc', 'thread:delegated-task:command%3Amcp%3Amaster%3Adelegate-task%3Ax'):
            with self.assertRaises(SystemExit):
                self.check(thread, in_t3=True)

    def test_worker_is_blocked_from_group_chats_too(self):
        for thread in ('mcp:launch:abc', 'thread:delegated-task:command%3Amcp%3Amaster%3Adelegate-task%3Ax'):
            with self.assertRaises(SystemExit):
                self.check(thread, chat=-111, in_t3=True)

    def test_empty_thread_inside_t3_is_blocked_for_private_and_group_chats(self):
        for chat in (tglib.OWNER_ID, -111):
            with self.assertRaises(SystemExit):
                self.check('', chat=chat, in_t3=True)

    def test_master_routines_and_non_t3_callers_are_allowed(self):
        for chat in (tglib.OWNER_ID, -111):
            for thread, in_t3 in (('mcp:master', True), ('mcp:routines', True), ('', False)):
                self.check(thread, chat=chat, in_t3=in_t3)

    def test_retired_master_can_deliver_only_its_unexpired_scheduled_report(self):
        permission = {'thread': 'mcp:old', 'request_id': 'report', 'expires_at': 200}
        with patch.dict(tglib.CONFIG, {**CONFIG, 'tg_send_scheduled_receipt': permission}), \
             patch.object(tgsend.time, 'time', return_value=100), \
             patch.object(tgsend, 'in_t3_context', return_value=True):
            tgsend.check_sender('mcp:old', tglib.OWNER_ID, 'report')
            for thread, request, chat in [('mcp:old', None, tglib.OWNER_ID),
                                          ('mcp:other', 'report', tglib.OWNER_ID),
                                          ('mcp:old', 'report', -111)]:
                with self.assertRaises(SystemExit):
                    tgsend.check_sender(thread, chat, request)
            permission['expires_at'] = 90
            with self.assertRaises(SystemExit):
                tgsend.check_sender('mcp:old', tglib.OWNER_ID, 'report')

    def test_disabled_flag_is_not_blocked(self):
        self.check('mcp:launch:abc', config={'tg_send_guard': False}, in_t3=True)
        self.check('', chat=-100, config={'tg_send_guard': False}, in_t3=True)

    def test_in_t3_context_detects_cgroup_env_and_ancestors(self):
        with tempfile.TemporaryDirectory() as tmp:
            t3_cg = Path(tmp) / 'cg_t3'
            t3_cg.write_text('0::/system.slice/t3code-main.service\n')
            sys_cg = Path(tmp) / 'cg_sys'
            sys_cg.write_text('0::/system.slice/tg-chief-health.service\n')
            self.assertTrue(tgsend._cgroup_in_t3(t3_cg))
            t3_cg.write_text('0::/system.slice/tochi-t3.service\n')
            self.assertTrue(tgsend._cgroup_in_t3(t3_cg))
            self.assertFalse(tgsend._cgroup_in_t3(sys_cg))
        with patch.object(tgsend, '_cgroup_in_t3', return_value=False), \
             patch.object(tgsend, '_ancestor_t3_info', return_value=('', '', False)):
            with patch.dict('os.environ', {'HOME': '/example', 'TG_SEND_ORIGIN': 'service'}, clear=True):
                self.assertFalse(tgsend.in_t3_context())
            for env in ({'T3CODE_THREAD_ID': ''}, {'T3CODE_HOME': '/example/.t3'}, {'ANTIGRAVITY_AGENT': '1'}):
                with patch.dict('os.environ', env, clear=True):
                    self.assertTrue(tgsend.in_t3_context())
        with patch.object(tgsend, '_cgroup_in_t3', return_value=False), \
             patch.object(tgsend, '_ancestor_t3_info', return_value=('', '', True)), \
             patch.dict('os.environ', {}, clear=True):
            self.assertTrue(tgsend.in_t3_context())

    def test_sender_thread_resolves_antigravity_and_blocks_env_spoofing(self):
        import json as _json
        import sqlite3
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / 'statev2.sqlite'
            conn = sqlite3.connect(db_path)
            conn.execute(
                'CREATE TABLE orchestration_v2_projection_provider_threads '
                '(thread_id TEXT, provider TEXT, updated_at TEXT, payload_json TEXT)'
            )
            conn.execute(
                'INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)',
                ('mcp:master', 'antigravity', '2026-12-03T19:00:00Z',
                 _json.dumps({'nativeThreadRef': {'nativeId': 'conv-master'}})),
            )
            conn.execute(
                'INSERT INTO orchestration_v2_projection_provider_threads VALUES (?, ?, ?, ?)',
                ('thread:delegated-task:worker1', 'antigravity', '2026-12-03T19:01:00Z',
                 _json.dumps({'nativeThreadRef': {'nativeId': 'conv-worker'}})),
            )
            conn.commit()
            conn.close()
            self.assertEqual(tgsend._thread_from_antigravity('conv-master', db_path), 'mcp:master')
            self.assertEqual(tgsend._thread_from_antigravity('conv-worker', db_path), 'thread:delegated-task:worker1')
            self.assertEqual(tgsend._thread_from_antigravity('unknown', db_path), '')
            # Immutable ancestor T3CODE_THREAD_ID beats spoofed os.environ['T3CODE_THREAD_ID']
            with patch.object(tgsend, '_ancestor_t3_info', return_value=('mcp:real-worker', '', True)), \
                 patch.dict('os.environ', {'T3CODE_THREAD_ID': 'mcp:master'}, clear=True):
                self.assertEqual(tgsend.sender_thread(), 'mcp:real-worker')
            # Immutable ancestor ANTIGRAVITY_CONVERSATION_ID beats spoofed T3CODE_THREAD_ID
            orig_lookup = tgsend._thread_from_antigravity
            with patch.object(tgsend, '_ancestor_t3_info', return_value=('', 'conv-worker', True)), \
                 patch.object(tgsend, '_thread_from_antigravity', side_effect=lambda cid: orig_lookup(cid, db_path)), \
                 patch.dict('os.environ', {'T3CODE_THREAD_ID': 'mcp:master'}, clear=True):
                self.assertEqual(tgsend.sender_thread(), 'thread:delegated-task:worker1')
            # Agent ancestor with stripped env cannot spoof T3CODE_THREAD_ID
            with patch.object(tgsend, '_ancestor_t3_info', return_value=('', '', True)), \
                 patch.dict('os.environ', {'T3CODE_THREAD_ID': 'mcp:master'}, clear=True):
                self.assertEqual(tgsend.sender_thread(), '')


MASTER = {'tg_send_guard': True, 'master_thread': 'mcp:master', 'tg_send_allowed_threads': ['mcp:routines']}
OWNER = tglib.OWNER_ID


class ButtonsTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / 'actions.sqlite'
        self.store = actions.Store(self.path)
        patcher = patch.dict(tglib.CONFIG, MASTER, clear=False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def buttons(self, text, thread='mcp:master', chat=OWNER):
        return tgsend.with_buttons(text, thread, chat, store=self.store)

    def test_master_choices_become_keyboard_without_marker(self):
        text, markup = self.buttons('Выкатывать?\n[[choices: Деплой | Позже]]')
        self.assertEqual(text, 'Выкатывать?')
        self.assertEqual([r[0]['text'] for r in markup['inline_keyboard']], ['Деплой', 'Позже'])

    def test_confirm_is_two_step_and_shows_action(self):
        text, markup = self.buttons('Готово.\n[[confirm: деплой примера на прод]]')
        self.assertIn('**Подтвердить:** деплой примера на прод', text)
        row = markup['inline_keyboard'][0]
        self.assertEqual([b['callback_data'][:2] for b in row], ['k:', 'k:'])
        self.assertTrue(row[0]['callback_data'].endswith(':y'))  # первый шаг, не сразу «Точно, да»

    def test_routines_and_non_t3_senders_get_buttons_workers_do_not(self):
        marker = 'Текст\n[[choices: А | Б]]'
        with patch.object(tgsend, 'in_t3_context', return_value=False):
            for thread in ('mcp:routines', ''):
                self.assertIsNotNone(self.buttons(marker, thread)[1])
        with patch.object(tgsend, 'in_t3_context', return_value=True):
            self.assertIsNotNone(self.buttons(marker, 'mcp:routines')[1])
            self.assertEqual(self.buttons(marker, ''), (marker, None))
        self.assertEqual(self.buttons(marker, 'mcp:worker'), (marker, None))

    def test_other_chat_and_no_marker_are_unchanged(self):
        marker = 'Текст\n[[choices: А | Б]]'
        self.assertEqual(self.buttons(marker, chat=-100), (marker, None))
        self.assertEqual(self.buttons('Просто текст'), ('Просто текст', None))
        self.assertEqual(self.buttons('Формат: [[choices: А | Б]] в тексте'), ('Формат: [[choices: А | Б]] в тексте', None))

    def test_markup_goes_under_last_part_of_long_text(self):
        markup = {'inline_keyboard': [[{'text': 'А', 'callback_data': 'c:t:0'}]]}
        payloads = tglib.text_payloads(OWNER, ('Строка\n' * 1500), markup=markup)
        self.assertGreater(len(payloads), 1)
        self.assertEqual([('reply_markup' in p) for p in payloads], [False] * (len(payloads) - 1) + [True])

    def test_send_text_sends_markup(self):
        markup = {'inline_keyboard': [[{'text': 'А', 'callback_data': 'c:t:0'}]]}
        sent = []
        with patch.object(tglib, 'call_with_entities', lambda method, data, files=None: sent.append((method, data))):
            tglib.send_text(OWNER, 'Привет', markup=markup)
            tglib.send_text(OWNER, 'Без кнопок')
        self.assertEqual(sent[0][1]['reply_markup'], markup)
        self.assertNotIn('reply_markup', sent[1][1])

    def test_press_on_tgsend_button_reaches_master_like_bridge_button(self):
        """Кнопка из tg-send проходит тот же обработчик моста: токен из той же БД, двухшаговый confirm, сообщение мастеру."""
        import bridge
        from test_delivery import FakeApi
        api, started = FakeApi(), []
        with patch.object(actions, 'DB_PATH', self.path), patch('tglib.call', api), \
             patch.object(bridge, 'send_button_press', lambda m, text, note: started.append((text, note))):
            text, markup = self.buttons('Готово.\n[[confirm: деплой примера на прод]]')

            def press(markup, col=0):
                bridge.handle_callback({'id': 'q', 'from': {'id': OWNER}, 'data': markup['inline_keyboard'][0][col]['callback_data'],
                                        'message': {'message_id': 7, 'chat': {'id': OWNER, 'type': 'private'}, 'text': text,
                                                    'reply_markup': markup}})
            press(markup)
            self.assertEqual(started, [])
            second = api.of('editMessageReplyMarkup')[-1]['reply_markup']
            press(second)
            press(second)  # повтор не уходит второй раз
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0][0], 'Да, подтверждаю')
        self.assertIn('деплой примера на прод', started[0][1])


BUG_TEXT = ('**Подготовлен отчёт по тестовому проекту.**\n\n'
            'Текст:\n\n```\nГотово! Что поменялось:\n1. Обложка.\n2. Таблица.\n```\n\n'
            '[[confirm: Отправить команде обновление]]')


class SendHarness:
    """Запуск tg-send целиком (stdin, код выхода, stdout) с подменой только HTTP-слоя Bot API."""

    def run_send(self, api, argv=('-',), text=BUG_TEXT, rich=False):
        import io
        import flow_store
        from contextlib import redirect_stdout, redirect_stderr
        out, err = io.StringIO(), io.StringIO()
        with tempfile.TemporaryDirectory() as tmp, flow_store.provenance(), \
             patch.object(flow_store, 'FlowStore', return_value=flow_store.FlowStore(Path(tmp) / 'receipt.sqlite')), \
             patch.object(actions, 'DB_PATH', Path(tmp) / 'a.sqlite'), \
             patch.dict(tglib.CONFIG, {**MASTER, 'rich_replies': rich}, clear=False), \
             patch.object(tgsend, '_ancestor_t3_info', return_value=('', '', False)), \
             patch.dict('os.environ', {'T3CODE_THREAD_ID': 'mcp:master', 'ANTIGRAVITY_CONVERSATION_ID': ''}), \
             patch('sys.argv', ['tg-send', *argv]), patch('sys.stdin', io.StringIO(text)), \
             patch.object(tglib, '_raw_request', api), patch.object(tglib, 'allowed_chats', lambda: {OWNER}), \
             patch.object(tgsend.tgsend_app, 'mirror') as mirror, redirect_stdout(out), redirect_stderr(err):
            self.app_mirror = mirror
            code = 0
            try:
                tgsend.main()
            except SystemExit as exit_:
                code = exit_.code if isinstance(exit_.code, int) else 1
                err.write(str(exit_.code))
        return code, out.getvalue(), err.getvalue()


class RunTests(SendHarness, unittest.TestCase):
    def test_message_with_code_block_and_confirm_is_sent_once_with_buttons(self):
        calls = []

        def api(method, data=None, files=None, timeout=30, api_base=None):
            calls.append((method, data))
            return {'ok': True, 'result': {'message_id': 31, 'chat': {'id': OWNER}}}
        code, out, _ = self.run_send(api)
        self.assertEqual((code, len(calls)), (0, 1))
        method, data = calls[0]
        self.assertEqual(method, 'sendMessage')
        self.assertEqual(data['chat_id'], OWNER)
        self.assertNotIn('[[', data['text'])
        self.assertIn('Подтвердить: Отправить команде', data['text'])
        self.assertIn('Готово! Что поменялось:', data['text'])
        self.assertEqual({e['type'] for e in data['entities']}, {'bold', 'pre'})
        rows = data['reply_markup']['inline_keyboard']
        self.assertEqual([b['callback_data'][:2] for b in rows[0]], ['k:', 'k:'])
        self.assertEqual(rows[1][0]['callback_data'][:2], 'p:')  # кнопка «Копировать» под блоком кода
        self.assertIn('message_id=31', out)

    def test_bot_api_error_gives_nonzero_exit_and_no_ok(self):
        code, out, err = self.run_send(lambda *a, **k: {'ok': False, 'error_code': 400, 'description': "Bad Request: can't parse entities"})
        self.assertNotEqual(code, 0)
        self.assertNotIn('ok', out)
        self.assertIn('НЕ доставлено', err)
        self.assertIn('400', err)

    def test_network_error_gives_nonzero_exit_and_no_ok(self):
        def down(*a, **k):
            raise OSError('connection reset')
        code, out, err = self.run_send(down)
        self.assertNotEqual(code, 0)
        self.assertEqual(out, '')
        self.assertIn('доставка не подтверждена', err)

    def test_reply_without_message_id_is_not_ok(self):
        code, out, err = self.run_send(lambda *a, **k: {'ok': True, 'result': True})
        self.assertNotEqual(code, 0)
        self.assertNotIn('ok', out)
        self.assertIn('message_id', err)

    def test_long_text_reports_every_part(self):
        ids = iter(range(10, 20))
        code, out, _ = self.run_send(lambda *a, **k: {'ok': True, 'result': {'message_id': next(ids)}}, text='Строка\n' * 1500)
        self.assertEqual(code, 0)
        self.assertRegex(out, r'message_id=10,11')


TABLE_TEXT = '**Итоги**\n\n| Показатель | Значение |\n|---|---|\n| Письма | 38 |\n| Ответы | 2 |\n\n[[choices: Да | Нет]]'


class RichTests(SendHarness, unittest.TestCase):
    """tg-send в личку владельца шлёт rich message, как мост (флаг rich_replies); сбой rich -> прежний sendMessage."""

    def run_send(self, api, argv=('-',), text=TABLE_TEXT, rich=True):
        return super().run_send(api, argv, text, rich)

    def test_table_and_marker_go_as_one_rich_message_with_buttons(self):
        calls = []

        def api(method, data=None, files=None, timeout=30, api_base=None):
            calls.append((method, data))
            return {'ok': True, 'result': {'message_id': 4001, 'chat': {'id': OWNER}}}
        code, out, _ = self.run_send(api)
        self.assertEqual((code, len(calls)), (0, 1))
        method, data = calls[0]
        self.assertEqual(method, 'sendRichMessage')
        self.assertIn('| Показатель | Значение |\n|---|---|\n| Письма | 38 |', data['rich_message']['markdown'])
        self.assertNotIn('[[', data['rich_message']['markdown'])
        self.assertNotIn('_fallback', data)
        self.assertEqual([r[0]['text'] for r in data['reply_markup']['inline_keyboard']], ['Да', 'Нет'])
        self.assertEqual(out.strip(), f'ok chat={OWNER} message_id=4001')

    def test_rich_rejected_falls_back_to_entities_message(self):
        calls = []

        def api(method, data=None, files=None, timeout=30, api_base=None):
            calls.append(method)
            if method == 'sendRichMessage':
                return {'ok': False, 'error_code': 400, 'description': 'Bad Request: rich message is invalid'}
            return {'ok': True, 'result': {'message_id': 4002}}
        code, out, _ = self.run_send(api)
        self.assertEqual((code, calls), (0, ['sendRichMessage', 'sendMessage']))
        self.assertIn('message_id=4002', out)

    def test_rich_and_fallback_both_rejected_is_nonzero(self):
        code, out, err = self.run_send(lambda *a, **k: {'ok': False, 'error_code': 400, 'description': 'Bad Request'})
        self.assertNotEqual(code, 0)
        self.assertNotIn('ok', out)
        self.assertIn('НЕ доставлено', err)

    def test_plain_flag_flag_off_other_chat_and_huge_text_use_send_message(self):
        methods = []

        def api(method, data=None, files=None, timeout=30, api_base=None):
            methods.append(method)
            return {'ok': True, 'result': {'message_id': 1}}
        self.run_send(api, argv=('--plain', '-'))
        self.run_send(api, rich=False)
        self.run_send(api, text='Строка\n' * 6000)
        self.assertEqual(methods[0], 'sendMessage')
        self.assertEqual(methods[1], 'sendMessage')
        self.assertTrue(all(m == 'sendMessage' for m in methods[2:]))


class AppMirrorTests(SendHarness, unittest.TestCase):
    def api(self, *args, **kwargs):
        return {'ok': True, 'result': {'message_id': 999}}

    def test_owner_mirror_has_shared_token_and_request_id(self):
        with patch.dict(tglib.CONFIG, {'tochi_app_enabled': True}):
            code, _, _ = self.run_send(self.api, argv=('--request-id', 'stable', '-'), text='Тест\n[[choices: А | Б]]')
        self.assertEqual(code, 0)
        text, key, token = self.app_mirror.call_args.args
        self.assertNotIn('[[', text)
        self.assertEqual(key, 'stable')
        self.assertTrue(token)

    def test_owner_mirror_skipped_when_tochi_app_disabled(self):
        with patch.dict(tglib.CONFIG, {'tochi_app_enabled': False}):
            code, _, _ = self.run_send(self.api, argv=('--request-id', 'stable', '-'), text='Тест')
        self.assertEqual(code, 0)
        self.app_mirror.assert_not_called()

    def test_agy_in_t3_ancestor_comms(self):
        self.assertIn('agy', tgsend.T3_ANCESTOR_COMMS)

    def test_explicit_chat_reply_and_dry_run_do_not_mirror(self):
        for argv in [('--chat', str(OWNER), '-'), ('--reply', '123', '-'), ('--dry-run', '-')]:
            code, _, _ = self.run_send(self.api, argv=argv)
            self.assertEqual(code, 0)
            self.app_mirror.assert_not_called()

    def test_failed_telegram_does_not_mirror(self):
        self.run_send(lambda *a, **k: {'ok': False, 'error_code': 400, 'description': 'bad'})
        self.app_mirror.assert_not_called()

    def test_repeat_request_reuses_telegram_decision(self):
        from flow_store import KEY
        with tempfile.TemporaryDirectory() as tmp, patch.object(actions, 'DB_PATH', Path(tmp) / 'a.sqlite'), patch.dict(tglib.CONFIG, MASTER):
            context = KEY.set('same-request')
            try:
                a = tgsend.with_buttons('Тест\n[[choices: А | Б]]', 'mcp:master', OWNER)
                b = tgsend.with_buttons('Тест\n[[choices: А | Б]]', 'mcp:master', OWNER)
                self.assertEqual(a, b)
            finally:
                KEY.reset(context)

    def test_app_failure_warns_once(self):
        import io
        from contextlib import redirect_stderr
        import tgsend_app
        for failure in [OSError('unavailable'), __import__('subprocess').TimeoutExpired('app', 5)]:
            err = io.StringIO()
            with patch.object(tgsend_app.subprocess, 'run', side_effect=failure), redirect_stderr(err):
                tgsend_app.mirror('Тест', 'failure')
            self.assertEqual(len(err.getvalue().splitlines()), 1)

    def test_photo_and_document_mirror_caption_with_buttons(self):
        with patch.dict(tglib.CONFIG, {'tochi_app_enabled': True}):
            for option, suffix in [('--photo', '.png'), ('--file', '.txt')]:
                with tempfile.NamedTemporaryFile(suffix=suffix) as file:
                    code, _, _ = self.run_send(self.api, argv=(option, file.name, '-'), text='Подпись\n[[choices: А | Б]]')
                    self.assertEqual(code, 0)
                    text, _, token = self.app_mirror.call_args.args
                    self.assertEqual(text, 'Подпись')
                    self.assertEqual(self.app_mirror.call_args.kwargs['attachment'], str(Path(file.name).resolve()))
                    self.assertNotIn('[[', text)
                    self.assertTrue(token)

    def test_app_failure_keeps_telegram_receipt(self):
        import io
        import flow_store
        from contextlib import redirect_stdout, redirect_stderr
        with tempfile.TemporaryDirectory() as tmp, flow_store.provenance(), \
             patch.object(flow_store, 'FlowStore', return_value=flow_store.FlowStore(Path(tmp) / 'receipt.sqlite')), \
             patch.object(actions, 'DB_PATH', Path(tmp) / 'a.sqlite'), \
             patch.dict(tglib.CONFIG, {**MASTER, 'rich_replies': False, 'tochi_app_enabled': True}), \
             patch.object(tgsend, '_ancestor_t3_info', return_value=('', '', False)), \
             patch.dict('os.environ', {'T3CODE_THREAD_ID': 'mcp:master', 'ANTIGRAVITY_CONVERSATION_ID': ''}), \
             patch('sys.argv', ['tg-send', 'Тест']), patch.object(tglib, '_raw_request', self.api), \
             patch.object(tglib, 'allowed_chats', lambda: {OWNER}), \
             patch.object(tgsend.tgsend_app.subprocess, 'run', side_effect=OSError('down')), \
             redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()) as err:
            tgsend.main()
        self.assertIn('message_id=999', out.getvalue())
        self.assertEqual(err.getvalue().count('warn:'), 1)

class FinalAppMirrorTests(unittest.TestCase):
    def test_full_final_and_shared_button(self):
        import tgsend_app
        event = {'threadId': tglib.CONFIG['master_thread'], 'runId': 'final-fixture',
                 'text': 'Полный черновик\n[[confirm: публикация]]',
                 'deliveries': [{'method': 'sendMessage', 'data': {'chat_id': OWNER,
                     'reply_markup': {'inline_keyboard': actions.confirm_rows('abcdef123456')}}}]}
        with patch.object(tgsend_app, 'mirror') as mirror:
            tgsend_app.mirror_final(event)
            self.assertEqual(mirror.call_args.args, ('Полный черновик\n\n**Подтвердить:** публикация', 'final:final-fixture', 'abcdef123456'))
            mirror.reset_mock()
            for excluded in ({**event, 'threadId': 'worker'}, {**event, 'status': 'running'}, {**event, 'deliveries': []}):
                tgsend_app.mirror_final(excluded)
            tgsend_app.mirror_final(event, {'chat': {'id': -42}})
            self.assertFalse(mirror.called)


class GuestMediaTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(tglib.CONFIG, allow_guests=True))

    def test_cli_requires_master_and_file(self):
        for sender, args in [('mcp:routines', ['--file', 'x.docx']),
                             ('worker', ['--photo', 'x.png']),
                             ('', ['--file', 'x.docx']),
                             ('mcp:master', ['текст'])]:
            with self.subTest(sender=sender), patch.dict(tglib.CONFIG, CONFIG), \
                 patch.object(tgsend, 'sender_thread', return_value=sender), \
                 patch('sys.argv', ['tg-send', '--guest-inline-id', 'inline', *args]), \
                 patch('tglib.send_guest_media') as send, self.assertRaises(SystemExit):
                tgsend.main()
            send.assert_not_called()

    def test_cli_routes_docx_to_guest_without_app_mirror(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'report.docx'
            path.touch()
            with patch.dict(tglib.CONFIG, CONFIG), patch.object(tgsend, 'sender_thread', return_value='mcp:master'), \
                 patch('sys.argv', ['tg-send', '--guest-inline-id', 'inline', '--file', str(path), '**Готово**']), \
                 patch('tglib.send_guest_media', return_value=({'message_id': 1}, True)) as send, \
                 patch('tgsend_app.mirror') as mirror:
                tgsend.main()
        send.assert_called_once_with('inline', path, 'document', '**Готово**', formatted=None)
        mirror.assert_not_called()

    def test_media_is_uploaded_then_edited_with_file_id(self):
        for kind, upload, media in [('document', 'sendDocument', {'document': {'file_id': 'doc'}}),
                                    ('photo', 'sendPhoto', {'photo': [{'file_id': 'small'}, {'file_id': 'photo'}]})]:
            with self.subTest(kind=kind), patch('tglib.call', side_effect=[{'message_id': 1, **media}, True]) as api:
                path = Path('report.docx' if kind == 'document' else 'image.png')
                copy, edited = tglib.send_guest_media('inline', path, kind, '**Подпись**')
            self.assertEqual(copy['message_id'], 1)
            self.assertTrue(edited)
            first, second = api.call_args_list
            self.assertEqual(first.args[0], upload)
            self.assertEqual(first.args[1]['chat_id'], OWNER)
            self.assertEqual(first.kwargs['files'], {kind: path})
            self.assertEqual(second.args[0], 'editMessageMedia')
            self.assertEqual(second.args[1]['inline_message_id'], 'inline')
            payload = second.args[1]['media']
            self.assertEqual(payload['media'], 'doc' if kind == 'document' else 'photo')
            self.assertEqual(payload['caption'], 'Подпись')
            self.assertEqual(payload['caption_entities'][0]['type'], 'bold')

    def test_long_caption_is_shortened_and_full_text_goes_to_owner(self):
        caption = '📄' * 600
        with patch('tglib.send_file', return_value={'message_id': 1, 'document': {'file_id': 'doc'}}), \
             patch('tglib.call', return_value=True) as api, patch('tglib.send_text') as full:
            tglib.send_guest_media('inline', Path('report.docx'), 'document', caption, formatted=False)
        shown = api.call_args.args[1]['media']['caption']
        self.assertLessEqual(tglib.formatting.units(shown), 1024)
        self.assertTrue(shown.endswith(tglib.GUEST_MORE))
        full.assert_called_once_with(OWNER, caption, formatted=False)

    def test_media_entities_rejection_and_no_change_retry(self):
        with patch('tglib.send_file', return_value={'message_id': 1, 'document': {'file_id': 'doc'}}), \
             patch('tglib.call', side_effect=[
                 tglib.TelegramError("editMessageMedia: 400 can't parse entities"),
                 tglib.TelegramError('editMessageMedia: 400 message is not modified')]) as api:
            _, edited = tglib.send_guest_media('inline', Path('report.docx'), 'document', '**Подпись**')
        self.assertTrue(edited)
        self.assertEqual(api.call_count, 2)
        self.assertNotIn('caption_entities', api.call_args.args[1]['media'])

    def test_media_edit_rejection_keeps_private_copy_and_caption(self):
        path = Path('report.docx')
        upload = {'message_id': 1, 'document': {'file_id': 'doc'}}
        for code in (400, 403):
            with self.subTest(code=code), patch('tglib.send_file', return_value=upload) as send, \
                 patch('tglib.call', side_effect=[tglib.TelegramError(f'editMessageMedia: {code} denied'), {}]) as api, \
                 patch('tglib.send_text') as full:
                self.assertEqual(tglib.send_guest_media('inline', path, 'document', 'подпись'), (upload, False))
            send.assert_called_once_with(OWNER, path)
            self.assertEqual(api.call_args.args[0], 'sendMessage')
            self.assertEqual(api.call_args.args[1]['chat_id'], OWNER)
            full.assert_called_once_with(OWNER, 'подпись', formatted=None)

if __name__ == '__main__':
    unittest.main()
