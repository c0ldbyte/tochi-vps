import test_support  # Install offline boundaries before application imports.
"""Guest Mode (Bot API 10.0): гостевой вызов владельца, ответ через answerGuestQuery."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import actions
from delivery import Outbox

_TEMP = tempfile.TemporaryDirectory()
actions.DB_PATH = Path(_TEMP.name) / 'actions.sqlite'

import bridge
import notify
import tglib

bridge.PENDING_FILE = Path(_TEMP.name) / 'pending.json'
bridge.OFFSET_FILE = Path(_TEMP.name) / 'offset'
bridge.Outbox = lambda: Outbox(Path(_TEMP.name) / 'delivery.sqlite')
notify.Outbox = bridge.Outbox
bridge.BOT.update(id=111, username='test_bot')
tglib.CONFIG.update(rich_replies=False, rich_streaming=False)  # эти тесты про прежний формат; rich - в test_rich.py
OWNER = tglib.OWNER_ID


def guest_msg(caller=OWNER, text='@test_bot что думаешь?', chat=None, message_id=5, **extra):
    msg = {'message_id': message_id, 'date': 1, 'text': text, 'guest_query_id': 'gq-1',
           'chat': chat or {'id': -333, 'type': 'supergroup', 'title': 'Чужой чат'},
           'from': {'id': caller, 'first_name': 'X'}, 'guest_bot_caller_user': {'id': caller}}
    msg.update(extra)
    return msg


class FakeThread:
    started = []

    def __init__(self, target, args, daemon):
        self.args = args

    def start(self):
        FakeThread.started.append(self.args)


def setUpModule():
    guard = patch.dict(tglib.CONFIG, allow_guests=True)
    guard.start()
    unittest.addModuleCleanup(guard.stop)


class HandleGuestTests(unittest.TestCase):
    def setUp(self):
        FakeThread.started = []
        bridge.PENDING_FILE.write_text('{}')

    def test_stranger_is_ignored_silently(self):
        with patch('bridge.threading.Thread', FakeThread), patch('tglib.call') as call:
            bridge.handle_guest(guest_msg(caller=42))
        self.assertEqual(FakeThread.started, [])
        self.assertEqual(bridge.load_pending(), {})
        call.assert_not_called()

    def test_missing_query_id_is_ignored(self):
        msg = guest_msg()
        del msg['guest_query_id']
        with patch('bridge.threading.Thread', FakeThread):
            bridge.handle_guest(msg)
        self.assertEqual(FakeThread.started, [])

    def test_owner_call_goes_to_master_as_guest(self):
        with patch('bridge.threading.Thread', FakeThread), patch('tglib.call') as call:
            bridge.handle_guest(guest_msg())
        call.assert_not_called()  # ни реакции, ни статуса: бота в чате нет
        (msg, text, key), = FakeThread.started
        self.assertEqual((text, key), ('что думаешь?', '-333:5'))
        self.assertEqual(msg['chat']['type'], 'guest')
        self.assertEqual(msg['guest_query_id'], 'gq-1')
        self.assertIn(key, bridge.load_pending())

    def test_placeholder_persists_before_t3_and_is_registered(self):
        with patch('bridge.threading.Thread', FakeThread):
            bridge.handle_guest(guest_msg())
        msg, text, key = FakeThread.started[0]
        box = bridge.Outbox()
        inline_id = 'guest-inline-1'

        def submit(prompt):
            self.assertEqual(bridge.load_pending()[key]['input']['guest_inline_message_id'], inline_id)
            self.assertIn(f'tg-send --guest-inline-id {inline_id} --file', prompt)
            return 'Готово', 'guest-placeholder-test'

        with patch.dict(tglib.CONFIG, {'flow_enabled': False, 'rich_replies': False}), \
             patch('tglib.call', side_effect=[{'inline_message_id': inline_id}, True]) as api, \
             patch('bridge.Outbox', return_value=box), patch('bridge.ask_master', side_effect=submit), \
             patch('bridge.save_input_copy'):
            bridge.work(msg, text, key)
        placeholder, final = api.call_args_list
        self.assertEqual(placeholder.args[0], 'answerGuestQuery')
        self.assertEqual(placeholder.args[1]['result']['input_message_content']['message_text'], '⏳ Работаю…')
        self.assertEqual(final.args[0], 'editMessageText')
        self.assertEqual(final.args[1]['inline_message_id'], inline_id)
        self.assertEqual(box.route('guest-placeholder-test')['guest_inline_message_id'], inline_id)

    def test_placeholder_rejections_or_missing_id_keep_legacy_route(self):
        for response in ({}, True, tglib.TelegramError('answerGuestQuery: 400 expired'),
                         tglib.TelegramError('answerGuestQuery: 403 closed'), OSError('timeout')):
            with self.subTest(response=response):
                msg = guest_msg()
                api = Mock(side_effect=[response])
                with patch('tglib.call', api), patch('bridge.pending_update') as persist:
                    bridge.start_guest_reply(msg, 'key')
                persist.assert_not_called()
                self.assertEqual(bridge.delivery_plan(msg, 'ответ')[0]['method'], 'answerGuestQuery')

    def test_recovery_does_not_answer_guest_query_twice(self):
        msg = guest_msg(guest_inline_message_id='inline')
        with patch('tglib.call') as api:
            bridge.start_guest_reply(msg, 'key')
        api.assert_not_called()

    def test_private_chat_name_for_title(self):
        chat = {'id': 900, 'type': 'private', 'first_name': 'Автор', 'last_name': 'К'}
        with patch('bridge.threading.Thread', FakeThread):
            bridge.handle_guest(guest_msg(chat=chat))
        self.assertEqual(FakeThread.started[0][0]['chat']['title'], 'Автор К')

    def test_duplicate_update_is_not_started_twice(self):
        with patch('bridge.threading.Thread', FakeThread):
            bridge.handle_guest(guest_msg())
            bridge.handle_guest(guest_msg())
        self.assertEqual(len(FakeThread.started), 1)

    def test_prompt_has_guest_label_and_group_rules(self):
        msg = {**guest_msg(), 'chat': {'id': -1, 'type': 'guest', 'title': 'Чужой чат'}}
        prompt = bridge.build_prompt(msg, 'что думаешь?', [], [])
        self.assertIn('[Telegram · гость в чате «Чужой чат»]', prompt)
        self.assertIn('Guest Mode', prompt)
        self.assertIn('личное, финансы и рабочее не раскрывай', prompt)
        self.assertNotIn('--chat -1', prompt)
        self.assertNotIn('[[choices', prompt)

    def test_progress_never_posts_for_guest(self):
        msg = {**guest_msg(), 'chat': {'id': -1, 'type': 'guest'}}
        with patch('bridge.threading.Thread') as thread:
            bridge.Progress(msg, 'k').start()
        thread.assert_not_called()


class GuestPlanTests(unittest.TestCase):
    msg = {**guest_msg(), 'chat': {'id': -333, 'type': 'guest', 'title': 'Чужой чат'}}

    def test_short_answer_is_one_formatted_query_answer(self):
        plan = bridge.delivery_plan(self.msg, '**Да**, делай')
        self.assertEqual(len(plan), 1)
        self.assertEqual(plan[0]['method'], 'answerGuestQuery')
        data = plan[0]['data']
        self.assertEqual(data['guest_query_id'], 'gq-1')
        result = data['result']
        self.assertEqual(result['type'], 'article')
        self.assertLessEqual(len(result['id']), 64)
        content = result['input_message_content']
        self.assertEqual(content['message_text'], 'Да, делай')
        self.assertEqual(content['entities'][0]['type'], 'bold')

    def test_long_answer_is_cut_and_full_copy_goes_to_owner(self):
        plan = bridge.delivery_plan(self.msg, 'слово ' * 600)
        self.assertEqual(plan[0]['method'], 'answerGuestQuery')
        text = plan[0]['data']['result']['input_message_content']['message_text']
        self.assertTrue(text.endswith('…полностью - в личке'))
        self.assertLessEqual(len(text), bridge.GROUP_LIMIT + 40)
        self.assertTrue(all(p['method'] == 'sendMessage' and p['data']['chat_id'] == OWNER for p in plan[1:]))
        self.assertGreaterEqual(len(plan), 2)

    def test_buttons_markers_are_text_not_buttons(self):
        plan = bridge.delivery_plan(self.msg, 'Выбери\n[[choices: А | Б]]')
        content = plan[0]['data']['result']['input_message_content']
        self.assertIn('А / Б', content['message_text'])
        self.assertNotIn('reply_markup', plan[0]['data']['result'])

    def test_ack_marker_gets_text_reply(self):
        plan = bridge.delivery_plan(self.msg, tglib.ACK_MARKER)
        self.assertEqual(plan[0]['data']['result']['input_message_content']['message_text'], '👍 Записал')

    def test_inline_answer_and_utf16_limit(self):
        msg = {**self.msg, 'guest_inline_message_id': 'inline'}
        with patch.dict(tglib.CONFIG, {'rich_replies': False}):
            plan = bridge.delivery_plan(msg, '**' + '📄' * 900 + '**')
        first, *full = plan
        self.assertEqual(first['method'], 'editMessageText')
        self.assertEqual(first['data']['inline_message_id'], 'inline')
        self.assertTrue(first['data']['text'].endswith(tglib.GUEST_MORE))
        self.assertLessEqual(tglib.formatting.units(first['data']['text']), bridge.GROUP_LIMIT)
        self.assertEqual(first['data']['entities'][0]['type'], 'bold')
        self.assertTrue(all(p['data']['chat_id'] == OWNER for p in full))
        self.assertEqual(''.join(p['data']['text'] for p in full).count('📄'), 900)

    def test_regular_group_plan_unchanged(self):
        group = {'chat': {'id': -5, 'type': 'supergroup', 'title': 'G'}, 'message_id': 9}
        plan = bridge.delivery_plan(group, 'ответ')
        self.assertEqual(plan[0]['method'], 'sendMessage')
        self.assertEqual(plan[0]['data']['chat_id'], -5)


class DeliveryTests(unittest.TestCase):
    data = {'guest_query_id': 'gq-1', 'result': {'type': 'article', 'id': 'a', 'title': 'Точи',
            'input_message_content': {'message_text': 'Да', 'entities': [{'type': 'bold', 'offset': 0, 'length': 2}]}}}

    def test_deliver_part_calls_answer_guest_query(self):
        with patch('tglib.call', return_value={'inline_message_id': 'x'}) as call:
            tglib.deliver_part('answerGuestQuery', self.data)
        call.assert_called_once_with('answerGuestQuery', self.data, files=None)

    def test_rejected_entities_retry_without_formatting(self):
        errors = [tglib.TelegramError("answerGuestQuery: 400 Bad Request: can't parse entities"), {'ok': 1}]

        def fake(method, data, files=None):
            item = errors.pop(0)
            if isinstance(item, Exception):
                raise item
            return item
        with patch('tglib.call', side_effect=fake) as call:
            tglib.deliver_part('answerGuestQuery', self.data)
        retry = call.call_args_list[1][0][1]
        self.assertNotIn('entities', retry['result']['input_message_content'])
        self.assertEqual(retry['result']['input_message_content']['message_text'], 'Да')

    def test_expired_query_falls_back_to_owner_dm(self):
        def fake(method, data, files=None):
            if method == 'answerGuestQuery':
                raise tglib.TelegramError('answerGuestQuery: 400 Bad Request: GUEST_QUERY_EXPIRED')
            return {'message_id': 1}
        with patch('tglib.call', side_effect=fake) as call:
            tglib.deliver_part('answerGuestQuery', self.data)
        sent = [c for c in call.call_args_list if c[0][0] == 'sendMessage']
        self.assertEqual(len(sent), 2)
        self.assertTrue(all(c[0][1]['chat_id'] == OWNER for c in sent))
        self.assertEqual(sent[1][0][1]['text'], 'Да')

    def test_network_error_is_not_swallowed(self):
        with patch('tglib.call', side_effect=tglib.TelegramError('answerGuestQuery: HTTP 502')):
            with self.assertRaises(tglib.TelegramError):
                tglib.deliver_part('answerGuestQuery', self.data)

    def test_edit_unchanged_is_success_without_private_copy(self):
        with patch('tglib.call', side_effect=tglib.TelegramError(
                'editMessageText: 400 Bad Request: message is not modified')) as api:
            self.assertTrue(tglib.deliver_part('editMessageText', {'inline_message_id': 'i', 'text': 'Да'}))
        api.assert_called_once()

    def test_edit_rejection_delivers_text_in_private(self):
        for code in (400, 403):
            with self.subTest(code=code), patch('tglib.call', side_effect=[
                    tglib.TelegramError(f'editMessageText: {code} denied'), {}, {}]) as api:
                tglib.deliver_part('editMessageText', {'inline_message_id': 'i', 'text': 'Да'})
            self.assertEqual([c.args[0] for c in api.call_args_list],
                             ['editMessageText', 'sendMessage', 'sendMessage'])
            self.assertEqual(api.call_args.args[1]['text'], 'Да')
            self.assertEqual(api.call_args.args[1]['chat_id'], OWNER)

    def test_final_after_attachment_updates_caption_and_keeps_media(self):
        answer = '📄' * 600
        with patch('tglib.call', side_effect=[
                tglib.TelegramError('editMessageText: 400 Bad Request: there is no text in the message to edit'),
                True, {}]) as api:
            tglib.deliver_part('editMessageText', {'inline_message_id': 'i', 'text': answer})
        self.assertEqual([c.args[0] for c in api.call_args_list], ['editMessageText', 'editMessageCaption', 'sendMessage'])
        caption = api.call_args_list[1].args[1]
        self.assertEqual(caption['inline_message_id'], 'i')
        self.assertLessEqual(tglib.formatting.units(caption['caption']), 1024)
        self.assertTrue(caption['caption'].endswith(tglib.GUEST_MORE))
        self.assertEqual(api.call_args.args[1]['text'], answer)


class NotifierTests(unittest.TestCase):
    def setUp(self):
        self.box = bridge.Outbox()
        self.msg = {**guest_msg(), 'chat': {'id': -333, 'type': 'guest', 'title': 'Чужой чат'}}
        self.box.register_route('run-g', self.msg)

    def event(self, **kw):
        return {'runId': 'run-g', 'threadId': bridge.MASTER, 'text': 'ответ', 'status': 'completed',
                'parentThreadId': None, 'input': 'telegram', **kw}

    def test_running_status_is_not_posted_into_foreign_chat(self):
        self.assertEqual(notify.notification_plan(self.event(status='running')), [])

    def test_completed_goes_through_guest_answer(self):
        plan = notify.notification_plan(self.event())
        self.assertEqual([p['method'] for p in plan], ['answerGuestQuery'])

    def test_ack_is_text_not_reaction(self):
        plan = notify.notification_plan(self.event(text=tglib.ACK_MARKER))
        self.assertEqual([p['method'] for p in plan], ['answerGuestQuery'])


class MainLoopTests(unittest.TestCase):
    def test_guest_message_is_requested_and_dispatched(self):
        calls = []
        update = {'update_id': 7, 'guest_message': guest_msg()}

        def fake(method, data=None, files=None, timeout=30):
            calls.append((method, data))
            if method == 'getMe':
                return {'id': 111, 'username': 'test_bot'}
            if len(calls) > 2:
                raise KeyboardInterrupt
            return [update]
        with patch('tglib.call', side_effect=fake), patch('bridge.handle_guest') as guest, \
                patch.object(bridge, 'recover_pending'), patch.object(bridge, 'cleanup_inbox'), \
                patch.object(bridge, 'cleanup_tts_cache'):
            with self.assertRaises(KeyboardInterrupt):
                bridge.main()
        self.assertIn('guest_message', calls[1][1]['allowed_updates'])
        guest.assert_called_once_with(update['guest_message'])
        self.assertEqual(bridge.OFFSET_FILE.read_text(), '8')

    def test_guest_error_does_not_stop_bridge(self):
        calls = []

        def fake(method, data=None, files=None, timeout=30):
            calls.append(method)
            if method == 'getMe':
                return {'id': 111, 'username': 'test_bot'}
            if len(calls) > 2:
                raise KeyboardInterrupt
            return [{'update_id': 9, 'guest_message': guest_msg()}]
        with patch('tglib.call', side_effect=fake), patch('bridge.handle_guest', side_effect=RuntimeError('boom')), \
                patch.object(bridge, 'recover_pending'), patch.object(bridge, 'cleanup_inbox'), \
                patch.object(bridge, 'cleanup_tts_cache'):
            with self.assertRaises(KeyboardInterrupt):
                bridge.main()
        self.assertEqual(bridge.OFFSET_FILE.read_text(), '10')


if __name__ == '__main__':
    unittest.main()
