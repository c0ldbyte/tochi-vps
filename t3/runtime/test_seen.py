import test_support  # Install offline boundaries before application imports.
"""Отметки «просмотрено» и итог дня."""
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import actions
from delivery import Outbox

_TEMP = tempfile.TemporaryDirectory()
actions.DB_PATH = Path(_TEMP.name) / 'actions.sqlite'

import bridge
import notify
import seen
import seen_digest
import tglib

seen.DB_PATH = Path(_TEMP.name) / 'seen.sqlite'
bridge.Outbox = lambda: Outbox(Path(_TEMP.name) / 'delivery.sqlite')
notify.Outbox = bridge.Outbox
bridge.BOT.update(id=111, username='test_bot')
OWNER = tglib.OWNER_ID
TEST_ZONE = timezone(timedelta(hours=3))


def sent(message_id, text, markup=None, method='sendMessage', chat=OWNER, **extra):
    data = {'chat_id': chat, 'text': text, **extra}
    if markup:
        data['reply_markup'] = markup
    return method, data, {'message_id': message_id, 'chat': {'id': chat}}


class SeenBase(unittest.TestCase):
    def setUp(self):
        seen.DB_PATH.unlink(missing_ok=True)
        self.patch = patch.dict(tglib.CONFIG, {'seen_tracking': True, 'rich_replies': False, 'rich_streaming': False})
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def track(self, *args, **kw):
        method, data, result = sent(*args, **kw)
        seen.track(method, data, result, OWNER)

    def open_ids(self):
        return [item['message_id'] for item in seen.open_items()]


class ClassifyTests(unittest.TestCase):
    def test_question_choice_confirm_keyword(self):
        self.assertEqual(seen.classify('Беру второй вариант?'), 'question')
        self.assertEqual(seen.classify('**Выбор**\nКакой тариф\n\nнужен ответ?'), 'question')
        self.assertEqual(seen.classify('Выбери', {'inline_keyboard': [[{'text': 'А', 'callback_data': 'c:tok:0'}]]}), 'choice')
        self.assertEqual(seen.classify('Выбери', {'inline_keyboard': [[{'text': 'Да', 'callback_data': 'k:tok:y'}]]}), 'confirm')
        self.assertEqual(seen.classify('Счёт готов. Нужно оплатить до пятницы.'), 'keyword')
        self.assertEqual(seen.classify('Подтверди, пожалуйста, дату'), 'keyword')

    def test_plain_info_is_not_actionable(self):
        self.assertIsNone(seen.classify('Готово, всё выкачено.'))
        self.assertIsNone(seen.classify('Я уже оплатил счёт, вопрос закрыт.'))
        self.assertIsNone(seen.classify(''))

    def test_tts_button_and_service_texts_are_skipped(self):
        tts = {'inline_keyboard': [[{'text': '🔊 Озвучить', 'callback_data': 't:tok'}]]}
        self.assertIsNone(seen.classify('Длинный ответ без вопроса', tts))
        self.assertIsNone(seen.classify('⏳ работаю… 1 мин, готово?'))
        self.assertIsNone(seen.classify('**Итог дня: не ответил на 2**\n\n> закрыть?'))
        self.assertIsNone(seen.classify('Полный ответ для «Чат»:\n\nа как же?'))

    def test_title_prefers_question_line(self):
        self.assertEqual(seen.title_of('Длинное вступление\n\n**Что делаем с оплатой?**'), 'Что делаем с оплатой?')
        self.assertLessEqual(len(seen.title_of('слово ' * 100 + '?')), 80)


class TrackTests(SeenBase):
    def test_actionable_private_message_is_recorded(self):
        self.track(10, 'Оплатить счёт?')
        self.assertEqual(self.open_ids(), [10])

    def test_group_and_non_actionable_are_not_recorded(self):
        self.track(11, 'Оплатить?', chat=-5)
        self.track(12, 'Готово.')
        self.assertEqual(self.open_ids(), [])

    def test_rich_message_is_classified_from_markdown(self):
        method, data, result = 'sendRichMessage', {'chat_id': OWNER, 'rich_message': {'markdown': '## План\n\nСогласен?'}}, {'message_id': 13, 'chat': {'id': OWNER}}
        seen.track(method, data, result, OWNER)
        self.assertEqual(self.open_ids(), [13])

    def test_edit_of_status_into_question_is_recorded_but_closed_stays_closed(self):
        self.track(14, 'Вопрос?', method='editMessageText')
        self.assertEqual(self.open_ids(), [14])
        seen.close(14, 'reaction')
        self.track(14, 'Другой вопрос?', method='editMessageText')
        self.assertEqual(self.open_ids(), [])

    def test_tglib_call_hook_records_and_never_breaks_send(self):
        with patch('tglib._request', return_value={'ok': True, 'result': {'message_id': 15, 'chat': {'id': OWNER}}}):
            tglib.call('sendMessage', {'chat_id': OWNER, 'text': 'Ответишь?'})
        self.assertEqual(self.open_ids(), [15])
        with patch('tglib._request', return_value={'ok': True, 'result': {'message_id': 16, 'chat': {'id': OWNER}}}), \
                patch('seen.track', side_effect=RuntimeError('db locked')):
            self.assertEqual(tglib.call('sendMessage', {'chat_id': OWNER, 'text': 'Ответишь?'})['message_id'], 16)

    def test_flag_off_records_nothing(self):
        with patch.dict(tglib.CONFIG, {'seen_tracking': False}), \
                patch('tglib._request', return_value={'ok': True, 'result': {'message_id': 17, 'chat': {'id': OWNER}}}):
            tglib.call('sendMessage', {'chat_id': OWNER, 'text': 'Ответишь?'})
        self.assertEqual(self.open_ids(), [])

    def test_old_items_expire(self):
        seen.track(*sent(18, 'Старое?')[:2], sent(18, 'x')[2], OWNER, now=1000.0)
        self.assertEqual(self.open_ids(), [])


class CloseTests(SeenBase):
    def setUp(self):
        super().setUp()
        self.track(20, 'Первый вопрос?')
        self.track(21, 'Второй вопрос?')

    def test_reaction_from_owner_closes(self):
        bridge.handle_reaction({'chat': {'id': OWNER}, 'message_id': 20, 'user': {'id': OWNER}, 'new_reaction': [{'type': 'emoji', 'emoji': '👍'}]})
        self.assertEqual(self.open_ids(), [21])

    def test_removed_reaction_or_stranger_does_not_close(self):
        bridge.handle_reaction({'chat': {'id': OWNER}, 'message_id': 20, 'user': {'id': OWNER}, 'new_reaction': []})
        bridge.handle_reaction({'chat': {'id': OWNER}, 'message_id': 20, 'user': {'id': 42}, 'new_reaction': [{'type': 'emoji', 'emoji': '👍'}]})
        bridge.handle_reaction({'chat': {'id': -9}, 'message_id': 20, 'user': {'id': OWNER}, 'new_reaction': [{'type': 'emoji', 'emoji': '👍'}]})
        self.assertEqual(self.open_ids(), [20, 21])

    def test_reply_closes(self):
        with patch('bridge.persist_input', return_value=False):
            bridge.handle({'from': {'id': OWNER}, 'chat': {'id': OWNER, 'type': 'private'}, 'message_id': 99,
                           'text': 'да', 'reply_to_message': {'message_id': 21}})
        self.assertEqual(self.open_ids(), [20])

    def test_button_press_closes_even_for_chosen_stub(self):
        with patch('tglib.answer_ephemeral'):
            bridge.handle_callback({'id': 'q', 'from': {'id': OWNER}, 'data': actions.CHOSEN,
                                    'message': {'message_id': 20, 'chat': {'id': OWNER, 'type': 'private'}}})
        self.assertEqual(self.open_ids(), [21])

    def test_callback_from_stranger_does_not_close(self):
        with patch('tglib.answer_callback'):
            bridge.handle_callback({'id': 'q', 'from': {'id': 5}, 'data': 'c:x:0',
                                    'message': {'message_id': 20, 'chat': {'id': 5, 'type': 'private'}}})
        self.assertEqual(self.open_ids(), [20, 21])

    def test_flag_off_does_not_close(self):
        with patch.dict(tglib.CONFIG, {'seen_tracking': False}):
            bridge.seen_close(20, 'reaction')
        self.assertEqual(self.open_ids(), [20, 21])


class MarkerTests(SeenBase):
    def setUp(self):
        super().setUp()
        seen.track(*sent(30, 'Первый?')[:2], sent(30, 'x')[2], OWNER, now=100.0 + 10**10)
        seen.track(*sent(31, 'Второй?')[:2], sent(31, 'x')[2], OWNER, now=200.0 + 10**10)
        seen.EXPIRE_DAYS = 10**9

    def tearDown(self):
        seen.EXPIRE_DAYS = 3
        super().tearDown()

    def open_ids(self):
        return [item['message_id'] for item in seen.open_items(now=300.0 + 10**10, expire_days=10**9)]

    def test_strip_markers(self):
        self.assertEqual(seen.strip_markers('Ответ\n[[seen: last]]'), ('Ответ', ['last']))
        self.assertEqual(seen.strip_markers('[[seen]]\nОтвет'), ('Ответ', ['last']))
        self.assertEqual(seen.strip_markers('Ответ\n[[seen: 5, 6]]\n[[SEEN: all]]'), ('Ответ', ['5, 6', 'all']))
        self.assertEqual(seen.strip_markers('[[seen: last]]'), (None, ['last']))
        self.assertEqual(seen.strip_markers('обычный [[choices: А | Б]]'), ('обычный [[choices: А | Б]]', []))
        self.assertEqual(seen.strip_markers('текст в строке [[seen: last]] не маркер'), ('текст в строке [[seen: last]] не маркер', []))

    def test_last_closes_newest_open(self):
        self.assertEqual(bridge.apply_seen_markers('Продолжаем\n[[seen: last]]'), 'Продолжаем')
        self.assertEqual(self.open_ids(), [30])

    def test_ids_and_all(self):
        bridge.apply_seen_markers('ok\n[[seen: 30]]')
        self.assertEqual(self.open_ids(), [31])
        bridge.apply_seen_markers('ok2\n[[seen: all]]')
        self.assertEqual(self.open_ids(), [])

    def test_only_marker_becomes_ack(self):
        self.assertEqual(bridge.apply_seen_markers('[[seen: last]]'), tglib.ACK_MARKER)

    def test_rebuilt_plan_does_not_close_the_next_item(self):
        text = 'Ответ\n[[seen: last]]'
        bridge.apply_seen_markers(text)
        seen.track(*sent(32, 'Новый вопрос?')[:2], sent(32, 'x')[2], OWNER, now=250.0 + 10**10)
        bridge.apply_seen_markers(text)  # повторная сборка плана тем же ответом
        self.assertEqual(self.open_ids(), [30, 32])

    def test_marker_never_reaches_telegram_text(self):
        plan = bridge.delivery_plan({'chat': {'id': OWNER, 'type': 'private'}, 'message_id': 1}, 'Ответ\n[[seen: last]]')
        self.assertNotIn('seen', plan[0]['data']['text'])
        self.assertEqual(plan[0]['data']['text'], 'Ответ')

    def test_flag_off_still_strips_marker_but_closes_nothing(self):
        with patch.dict(tglib.CONFIG, {'seen_tracking': False}):
            self.assertEqual(bridge.apply_seen_markers('Ответ\n[[seen: all]]'), 'Ответ')
        self.assertEqual(self.open_ids(), [30, 31])

    def test_notifier_applies_marker_and_sends_ack_reaction_for_marker_only(self):
        box = bridge.Outbox()
        box.register_route('run-s', {'chat': {'id': OWNER, 'type': 'private'}, 'message_id': 7})
        event = {'runId': 'run-s', 'threadId': bridge.MASTER, 'text': '[[seen: last]]', 'status': 'completed',
                 'parentThreadId': None, 'input': 'telegram'}
        plan = notify.notification_plan(event)
        self.assertEqual(plan[0]['method'], 'setMessageReaction')
        self.assertEqual(self.open_ids(), [30])

    def test_notifier_strips_marker_from_text_answer(self):
        box = bridge.Outbox()
        box.register_route('run-t', {'chat': {'id': OWNER, 'type': 'private'}, 'message_id': 8})
        event = {'runId': 'run-t', 'threadId': bridge.MASTER, 'text': 'Вот ответ\n[[seen: all]]', 'status': 'completed',
                 'parentThreadId': None, 'input': 'telegram'}
        plan = notify.notification_plan(event)
        self.assertEqual(plan[0]['data']['text'], 'Вот ответ')
        self.assertEqual(self.open_ids(), [])


class DigestTests(SeenBase):
    def items(self):
        now = datetime(2026, 11, 10, 20, 0, tzinfo=TEST_ZONE).timestamp()
        seen.track(*sent(40, 'Оплатить **счёт**?')[:2], sent(40, 'x')[2], OWNER, now=now - 3600)
        seen.track(*sent(41, 'Выбор', {'inline_keyboard': [[{'text': 'А', 'callback_data': 'c:t:0'}]]})[:2], sent(41, 'x')[2], OWNER, now=now - 1800)
        return seen.open_items(now=now)

    def test_message_has_links_and_matching_entities(self):
        items = self.items()
        markdown, text, entities = seen.digest_message(items, 111, TEST_ZONE)
        self.assertTrue(markdown.startswith('**Итог дня: не ответил на 2**'))
        self.assertIn('[Оплатить счёт?](tg://openmessage?user_id=111&message_id=40) — 10.11 19:00', markdown)
        link = [e for e in entities if e['type'] == 'text_link']
        self.assertEqual(len(link), 2)
        units = text.encode('utf-16-le')
        shown = units[link[0]['offset'] * 2:(link[0]['offset'] + link[0]['length']) * 2].decode('utf-16-le')
        self.assertEqual(shown, 'Оплатить счёт?')
        self.assertTrue(link[1]['url'].endswith('message_id=41'))

    def test_digest_sends_one_rich_message(self):
        self.items()
        with patch.dict(tglib.CONFIG, {'rich_replies': True}), patch('seen.open_items', return_value=seen.open_items(now=datetime(2026, 11, 10, 20, tzinfo=TEST_ZONE).timestamp())), \
                patch('tglib.call', return_value={'message_id': 1}) as call:
            self.assertEqual(seen_digest.main(), 0)
        self.assertEqual(call.call_count, 1)
        self.assertEqual(call.call_args[0][0], 'sendRichMessage')
        self.assertEqual(call.call_args[0][1]['chat_id'], OWNER)

    def test_rich_rejected_falls_back_to_entities(self):
        self.items()
        methods = []

        def fake(method, data, files=None):
            methods.append(method)
            if method == 'sendRichMessage':
                raise tglib.TelegramError('sendRichMessage: 400 bad')
            return {'message_id': 1}
        with patch.dict(tglib.CONFIG, {'rich_replies': True}), patch('seen.open_items', return_value=seen.open_items(now=datetime(2026, 11, 10, 20, tzinfo=TEST_ZONE).timestamp())), \
                patch('tglib.call', side_effect=fake):
            self.assertEqual(seen_digest.main(), 0)
        self.assertEqual(methods, ['sendRichMessage', 'sendMessage'])

    def test_silent_when_nothing_open(self):
        with patch('tglib.call') as call:
            self.assertEqual(seen_digest.main(), 0)
        call.assert_not_called()

    def test_silent_when_flag_off(self):
        self.items()
        with patch.dict(tglib.CONFIG, {'seen_tracking': False}), patch('tglib.call') as call:
            self.assertEqual(seen_digest.main(), 0)
        call.assert_not_called()

    def test_send_failure_returns_error_code_without_raising(self):
        with patch('seen.open_items', return_value=[{'message_id': 1, 'title': 'Вопрос?', 'sent_at': 1.0}]), \
                patch('tglib.call', side_effect=tglib.TelegramError('sendMessage: 500 boom')):
            self.assertEqual(seen_digest.main(), 1)

    def test_digest_itself_is_not_tracked(self):
        markdown, text, _ = seen.digest_message(self.items(), 111, TEST_ZONE)
        seen.track('sendMessage', {'chat_id': OWNER, 'text': text}, {'message_id': 50, 'chat': {'id': OWNER}}, OWNER)
        seen.track('sendRichMessage', {'chat_id': OWNER, 'rich_message': {'markdown': markdown}}, {'message_id': 51, 'chat': {'id': OWNER}}, OWNER)
        self.assertNotIn(50, [i['message_id'] for i in seen.open_items(now=datetime(2026, 11, 10, 20, tzinfo=TEST_ZONE).timestamp())])


class MainLoopTests(SeenBase):
    def test_message_reaction_is_requested_and_dispatched(self):
        calls = []
        update = {'update_id': 7, 'message_reaction': {'chat': {'id': OWNER}, 'message_id': 1, 'user': {'id': OWNER}, 'new_reaction': [1]}}

        def fake(method, data=None, files=None, timeout=30):
            calls.append((method, data))
            if method == 'getMe':
                return {'id': 111, 'username': 'test_bot'}
            if len(calls) > 2:
                raise KeyboardInterrupt
            return [update]
        bridge.OFFSET_FILE = Path(_TEMP.name) / 'offset'
        with patch('tglib.call', side_effect=fake), patch('bridge.handle_reaction') as reaction, \
                patch.object(bridge, 'recover_pending'), patch.object(bridge, 'cleanup_inbox'), patch.object(bridge, 'cleanup_tts_cache'):
            with self.assertRaises(KeyboardInterrupt):
                bridge.main()
        self.assertIn('message_reaction', calls[1][1]['allowed_updates'])
        reaction.assert_called_once_with(update['message_reaction'])


if __name__ == '__main__':
    unittest.main()
