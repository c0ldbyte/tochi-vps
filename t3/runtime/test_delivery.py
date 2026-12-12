import test_support  # Install offline boundaries before application imports.
import rotation_common
import json
import tempfile
import time
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import actions
from delivery import Outbox

_ACTIONS = tempfile.TemporaryDirectory()
actions.DB_PATH = Path(_ACTIONS.name) / 'actions.sqlite'  # тесты не пишут кнопки в .private

from notify import accept, deliver_due, notification_plan
import bridge
import stage as stage_channel
import tglib
from bridge import delivery_plan
import notify

bridge.PENDING_FILE = Path(_ACTIONS.name) / 'pending.json'
tglib.CONFIG.update(status_widget_live=False, ephemeral_replies=False, rich_replies=False, rich_streaming=False)  # тесты не шлют реальные запросы
bridge.Outbox = lambda: Outbox(Path(_ACTIONS.name) / 'delivery.sqlite')
notify.Outbox = bridge.Outbox


class MasterWaitTests(unittest.TestCase):
    def test_waiting_defers_to_final_delivery_without_requesting_t3(self):
        proc = type('P', (), {'stdout': json.dumps({'status': 'waiting', 'runId': 'run-wait'}),
                              'stderr': '', 'returncode': 0})()
        with patch('subprocess.run', return_value=proc):
            self.assertEqual(bridge.ask_master('ответил выше'), (None, 'run-wait'))

    def test_telegram_prompt_keeps_questions_in_telegram(self):
        msg = {'chat': {'id': 1, 'type': 'private'}, 'message_id': 7}
        prompt = bridge.build_prompt(msg, 'делай', [], [])
        self.assertIn('Вопросы задавай здесь', prompt)
        self.assertIn('request_user_input', prompt)


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name) / 'delivery.sqlite'
        self.box = Outbox(self.path)
        self.event = {'runId': 'run-1', 'threadId': 'thread-1', 'title': 'Проверка',
                      'text': '**Готово**', 'status': 'completed', 'parentThreadId': None,
                      'completedAt': '2026-11-02T11:25:00Z', 'source': 'event'}

    def tearDown(self):
        self.temp.cleanup()

    def test_duplicate_events_and_restart_deliver_once(self):
        self.box.enqueue(self.event, 0)
        self.box.enqueue(self.event, 0)
        self.box = Outbox(self.path)
        with patch('tglib.call_with_entities', return_value={'message_id': 1}) as send:
            self.assertTrue(deliver_due(self.box))
            self.assertFalse(deliver_due(self.box))
            self.assertEqual(send.call_count, 1)
        self.box.enqueue(self.event, 0)
        self.assertIsNone(self.box.claim())

    def test_atomic_claim_between_bridge_and_notifier(self):
        self.box.enqueue(self.event, 0)
        with ThreadPoolExecutor(max_workers=2) as pool:
            claims = list(pool.map(lambda _: Outbox(self.path).claim('run-1'), range(2)))
        self.assertEqual(sum(c is not None for c in claims), 1)

    def test_direct_reply_wins_and_event_does_not_duplicate(self):
        self.box.enqueue(self.event, 0)
        with patch('tglib.call_with_entities') as send:
            event = {**self.event, 'deliveries': [{'method': 'editMessageText', 'data': {'text': 'Готово'}}]}
            self.box.enqueue(event, 0, replace_pending=True)
            self.assertTrue(self.box.dispatch(send, notification_plan, 'run-1'))
            self.assertEqual(send.call_count, 1)
            send.reset_mock()
            self.assertFalse(deliver_due(self.box))
            send.assert_not_called()

    def test_partial_send_resumes_from_next_chunk(self):
        self.event['text'] = 'Я' * 6000
        self.box.enqueue(self.event, 0)
        with patch('tglib.call_with_entities', side_effect=[{'message_id': 1}, OSError('network')]) as send:
            self.assertFalse(deliver_due(self.box))
            self.assertEqual(send.call_count, 2)
        with self.box.connect() as db:
            self.assertEqual(db.execute('SELECT cursor FROM deliveries').fetchone()[0], 1)
            db.execute('UPDATE deliveries SET ready_at=0')
        self.box = Outbox(self.path)
        with patch('tglib.call_with_entities', return_value={'message_id': 2}) as send:
            self.assertTrue(deliver_due(self.box))
            self.assertEqual(send.call_count, 1)

    def test_direct_failure_keeps_queued_reply(self):
        answer = 'А' * 6000
        plan = delivery_plan({'chat': {'id': 1, 'type': 'private'}, 'message_id': 22}, answer)
        self.box.enqueue({**self.event, 'text': answer, 'deliveries': plan}, 0)
        with patch('tglib.call_with_entities', side_effect=[{'message_id': 22}, OSError('network')]) as send:
            with self.assertRaises(OSError):
                self.box.dispatch(send, notification_plan, 'run-1')
        with self.box.connect() as db:
            row = db.execute('SELECT * FROM deliveries').fetchone()
            self.assertEqual(row['status'], 'pending')
            self.assertEqual(row['cursor'], 1)
            self.assertEqual(json.loads(row['payload'])['deliveries'], plan)
            db.execute('UPDATE deliveries SET ready_at=0')
        with patch('tglib.call_with_entities', return_value={'message_id': 23}) as send:
            self.assertTrue(deliver_due(Outbox(self.path)))
            send.assert_called_once_with(plan[1]['method'], plan[1]['data'])

    def test_identical_text_in_distinct_runs_is_not_lost(self):
        self.box.enqueue(self.event, 0)
        self.box.enqueue({**self.event, 'runId': 'run-2'}, 0)
        with patch('tglib.call_with_entities') as send:
            self.assertTrue(deliver_due(self.box))
            self.assertTrue(deliver_due(self.box))
            self.assertEqual(send.call_count, 2)

    def test_filter_old_direct_routines_and_children(self):
        config = {'exclude_thread_ids': ['routines']}
        start = '2026-11-02T11:20:00Z'
        self.assertTrue(accept(self.event, config, start))
        self.assertFalse(accept({**self.event, 'parentThreadId': 'parent'}, config, start))
        self.assertFalse(accept({**self.event, 'threadId': 'routines'}, config, start))
        self.assertFalse(accept({**self.event, 'input': 'telegram'}, config, '2026-11-02T11:30:00Z'))
        self.assertTrue(accept({**self.event, 'input': 'system'}, config, '2026-11-02T11:30:00Z'))

    def test_ack_marker_is_never_delivered(self):
        start = '2026-11-02T11:20:00Z'
        self.assertFalse(accept({**self.event, 'text': '[[ack]]'}, {}, start))
        self.assertFalse(accept({**self.event, 'text': '  [[ack]]\n'}, {}, start))
        self.assertTrue(accept({**self.event, 'text': 'Записал [[ack]]'}, {}, start))


class ReactionFlowTests(unittest.TestCase):
    def test_private_answer_is_reply_without_placeholder_edit(self):
        plan = delivery_plan({'chat': {'id': 1, 'type': 'private'}, 'message_id': 7}, 'Б' * 6000)
        self.assertEqual({p['method'] for p in plan}, {'sendMessage'})
        self.assertGreater(len(plan), 1)
        self.assertEqual(plan[0]['data']['reply_parameters'],
                         {'message_id': 7, 'allow_sending_without_reply': True})
        self.assertTrue(all('reply_parameters' not in p['data'] for p in plan[1:]))

    def test_long_group_answer_short_reply_in_group_full_in_private(self):
        msg = {'chat': {'id': -5, 'type': 'supergroup', 'title': 'G'}, 'message_id': 9}
        plan = delivery_plan(msg, 'В' * 3000)
        self.assertEqual(plan[0]['data']['chat_id'], -5)
        self.assertEqual(plan[0]['data']['reply_parameters']['message_id'], 9)
        self.assertTrue(all(p['data']['chat_id'] == tglib.OWNER_ID for p in plan[1:]))
        short = delivery_plan(msg, 'коротко')
        self.assertEqual(len(short), 1)
        self.assertEqual(short[0]['data']['chat_id'], -5)

    def test_acknowledge_falls_back_to_default_then_placeholder(self):
        custom = {'type': 'custom_emoji', 'custom_emoji_id': '1'}
        with patch.object(bridge, 'ACK_REACTION', custom), \
             patch('tglib.set_reaction', side_effect=[tglib.TelegramError('400'), True]) as react, \
             patch('tglib.send_text') as send:
            bridge.acknowledge(1, 2)
            self.assertEqual(react.call_args_list[1].args[2], bridge.DEFAULT_REACTION)
            send.assert_not_called()
        with patch('tglib.set_reaction', side_effect=tglib.TelegramError('400')), \
             patch('tglib.send_text') as send:
            bridge.acknowledge(1, 2)
            send.assert_called_once_with(1, '⏳ Передал мастеру', 2)

    def run_ack_work(self, reaction_effect):
        msg = {'chat': {'id': 1, 'type': 'private'}, 'message_id': 7}
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / 'delivery.sqlite'
        with patch.object(bridge, 'prepare', return_value=('запомни', [], [])), \
             patch.object(bridge, 'ask_master', return_value=(' [[ack]]\n', 'run-ack')), \
             patch.object(bridge, 'Outbox', lambda: Outbox(path)), \
             patch.object(bridge, 'pending_remove'), \
             patch('tglib.set_reaction', side_effect=reaction_effect) as react, \
             patch('tglib.send_text') as send, \
             patch('tglib.call_with_entities') as call:
            bridge.work(msg, 'запомни', '1:7')
        with Outbox(path).connect() as db:
            row = db.execute('SELECT status FROM deliveries WHERE run_id=?', ('run-ack',)).fetchone()
        call.assert_not_called()
        return react, send, row['status']

    def test_ack_marker_sets_done_reaction_without_message(self):
        react, send, status = self.run_ack_work([True])
        react.assert_called_once_with(1, 7, bridge.DONE_REACTION)
        send.assert_not_called()
        self.assertEqual(status, 'sent')

    def test_ack_marker_falls_back_to_short_reply(self):
        react, send, status = self.run_ack_work(tglib.TelegramError('400'))
        send.assert_called_once_with(1, 'Записал', 7)
        self.assertEqual(status, 'sent')

    def test_recover_pending_replies_to_original_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            pending = Path(tmp) / 'pending.json'
            pending.write_text(json.dumps({'1:5': {'chat': 1, 'message': 5}, '-3:8': {'chat': -3, 'placeholder': 9}}))
            with patch.object(bridge, 'PENDING_FILE', pending), patch('tglib.send_text') as send:
                bridge.recover_pending()
            send.assert_not_called()
            saved = json.loads(pending.read_text())
            self.assertEqual(set(saved), {'1:5', '-3:8'})
            self.assertIn('receipt_unknown', saved['1:5']['diagnostic'])



class FakeApi:
    """Подменяет tglib.call: записывает вызовы Bot API, sendMessage получает растущий message_id."""

    def __init__(self, fail=None):
        self.calls = []
        self.fail = fail or {}
        self.next_id = 100

    def __call__(self, method, data=None, files=None, timeout=30):
        self.calls.append((method, data))
        if method in self.fail:
            raise tglib.TelegramError(f"{method}: 400 {self.fail[method]}")
        if method == 'sendMessage':
            self.next_id += 1
            return {'message_id': self.next_id}
        return True

    def of(self, method):
        return [data for name, data in self.calls if name == method]


class ProgressFlowTests(unittest.TestCase):
    key = '1:7'
    msg = {'chat': {'id': 1, 'type': 'private'}, 'message_id': 7}

    def run_work(self, answer, run_id='run-p', delay=0.0, after=0.1, msg=None, api=None, preclaim=False, step=None, error=None):
        api = api or FakeApi()
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        db_path = Path(temp.name) / 'delivery.sqlite'
        pending = Path(temp.name) / 'pending.json'
        seen = {}

        def ask(prompt):
            time.sleep(delay)
            if error:
                raise error
            seen['pending'] = bridge.load_pending().get(self.key)
            return answer, run_id

        if preclaim:  # tg-chief-notify уже забрал этот runId
            box = Outbox(db_path)
            box.enqueue({'runId': run_id, 'text': answer, 'deliveries': []}, 0)
            box.claim(run_id)
        with patch.object(bridge, 'PENDING_FILE', pending), \
             patch.object(bridge, 'PROGRESS_AFTER', after), patch.object(bridge, 'PROGRESS_EVERY', 0.1), \
             patch.object(bridge, 'prepare', return_value=('текст', [], [])), \
             patch.object(bridge, 'ask_master', ask), \
             patch.object(bridge, 'current_step', return_value=step), \
             patch.object(bridge, 'Outbox', lambda: Outbox(db_path)), \
             patch('tglib.call', api):
            bridge.pending_add(self.key, {'chat': 1, 'message': 7})
            bridge.work(msg or self.msg, 'текст', self.key)
            self.leftover = bridge.load_pending()
        self.seen = seen
        return api

    def test_fast_answer_has_no_status_message(self):
        api = self.run_work('быстро', after=30)
        sent = api.of('sendMessage')
        self.assertEqual(len(sent), 1)
        self.assertEqual(sent[0]['text'], 'быстро')
        self.assertEqual(sent[0]['reply_parameters']['message_id'], 7)
        self.assertEqual(api.of('editMessageText') + api.of('deleteMessage'), [])
        self.assertEqual(self.leftover, {})

    def test_deferred_answer_sends_no_stale_question_and_final_arrives_once(self):
        api = self.run_work(None, run_id='run-wait', after=30)
        self.assertEqual(api.calls, [])
        self.assertEqual(self.leftover['1:7']['stage'], 'accepted')
        with tempfile.TemporaryDirectory() as tmp:
            box = Outbox(Path(tmp) / 'delivery.sqlite')
            event = {'runId': 'run-wait', 'threadId': bridge.MASTER, 'text': 'Работа запущена'}
            box.enqueue(event, 0)
            with patch('tglib.deliver_part') as send:
                self.assertTrue(deliver_due(box))
                self.assertFalse(deliver_due(box))
                send.assert_called_once()

    def test_slow_answer_status_is_edited_into_answer(self):
        api = self.run_work('**Готово**', delay=0.45, step='читаю тред')
        sent = api.of('sendMessage')
        self.assertEqual(len(sent), 1)  # только статус, ответ новым сообщением не уходит
        self.assertTrue(sent[0]['text'].startswith('⏳ работаю…'))
        self.assertEqual(sent[0]['reply_parameters']['message_id'], 7)
        self.assertEqual(self.seen['pending']['status'], 101)
        edits = api.of('editMessageText')
        self.assertGreaterEqual(len(edits), 2)  # хотя бы одна правка прогресса и финал
        self.assertTrue(all(e['message_id'] == 101 for e in edits))
        self.assertIn('читаю тред', edits[0]['text'])
        self.assertEqual(edits[-1]['text'], 'Готово')
        self.assertEqual(edits[-1]['entities'][0]['type'], 'bold')
        self.assertEqual(api.of('deleteMessage'), [])
        self.assertEqual(self.leftover, {})

    def test_ack_with_status_deletes_status_and_reacts(self):
        api = self.run_work(' [[ack]]\n', delay=0.3)
        self.assertEqual(len(api.of('sendMessage')), 1)
        self.assertEqual(api.of('deleteMessage'), [{'chat_id': 1, 'message_id': 101}])
        self.assertEqual(api.of('setMessageReaction')[-1]['reaction'], [bridge.DONE_REACTION])
        self.assertNotIn('[[ack]]', json.dumps(api.calls, ensure_ascii=False))

    def test_ack_without_status_sends_nothing_but_reaction(self):
        api = self.run_work('[[ack]]', after=30)
        self.assertEqual([name for name, _ in api.calls], ['setMessageReaction'])

    def test_long_answer_first_part_edits_status_rest_are_replies(self):
        api = self.run_work('Я' * 6000, delay=0.3)
        edits = api.of('editMessageText')
        final = edits[-1]
        self.assertEqual(final['message_id'], 101)
        self.assertEqual(len(final['text']), 4000)
        rest = api.of('sendMessage')[1:]
        self.assertEqual(len(rest), 1)
        self.assertEqual(len(rest[0]['text']), 2000)
        self.assertEqual(rest[0]['reply_parameters']['message_id'], 7)

    def test_status_dropped_when_notifier_delivered_run(self):
        api = self.run_work('ответ', delay=0.3, preclaim=True)
        self.assertEqual(len(api.of('sendMessage')), 1)
        self.assertEqual(api.of('deleteMessage'), [{'chat_id': 1, 'message_id': 101}])
        self.assertEqual([e['text'] for e in api.of('editMessageText') if not e['text'].startswith('⏳')], [])

    def test_status_edited_when_delete_fails_for_notifier_run(self):
        api = self.run_work('ответ', delay=0.3, preclaim=True, api=FakeApi(fail={'deleteMessage': 'cannot delete'}))
        self.assertEqual(api.of('editMessageText')[-1]['text'], '✅ ответ выше')

    def test_error_before_answer_turns_status_into_error(self):
        api = self.run_work('x', delay=0.3, error=RuntimeError('boom'))
        self.assertEqual(len(api.of('sendMessage')), 1)
        self.assertEqual(api.of('editMessageText')[-1]['text'], '❌ Ошибка моста: boom')
        api = self.run_work('x', after=30, error=RuntimeError('boom'))
        self.assertEqual(api.of('sendMessage')[-1]['text'], '❌ Ошибка моста: boom')

    def test_group_status_hides_step(self):
        group = {'chat': {'id': -5, 'type': 'supergroup', 'title': 'G'}, 'message_id': 7}
        with patch.object(bridge, 'current_step', return_value='секрет') as step:
            progress = bridge.Progress(group, '-5:7')
            self.assertNotIn('секрет', progress.text())
            step.assert_not_called()
            self.assertIn('секрет', bridge.Progress(self.msg, '1:7').text())

    def test_progress_disabled_by_zero(self):
        api = self.run_work('ответ', delay=0.25, after=0)
        self.assertEqual(len(api.of('sendMessage')), 1)
        self.assertEqual(api.of('editMessageText'), [])

    def test_deliver_part_falls_back_to_reply_when_status_gone(self):
        api = FakeApi(fail={'editMessageText': 'Bad Request: message to edit not found'})
        plan = delivery_plan(self.msg, 'ответ', status_id=55)
        with patch('tglib.call', api):
            tglib.deliver_part(plan[0]['method'], plan[0]['data'])
        sent = api.of('sendMessage')[0]
        self.assertEqual(sent['reply_parameters']['message_id'], 7)
        self.assertNotIn('message_id', sent)
        self.assertNotIn('reply_to_if_missing', sent)

    def test_recover_pending_edits_status_message(self):
        with tempfile.TemporaryDirectory() as tmp:
            pending = Path(tmp) / 'pending.json'
            pending.write_text(json.dumps({'1:5': {'chat': 1, 'message': 5, 'status': 90}, '1:6': {'chat': 1, 'message': 6}}))
            api = FakeApi()
            with patch.object(bridge, 'PENDING_FILE', pending), patch('tglib.call', api):
                bridge.recover_pending()
            self.assertEqual(api.calls, [])
            self.assertEqual(json.loads(pending.read_text())['1:5']['status'], 90)

    def test_current_step_reads_active_run_comment(self):
        data = {'thread': {'status': 'running', 'activeRunId': 'r2'},
                'messages': [{'role': 'assistant', 'runId': 'r1', 'text': 'старое'},
                             {'role': 'assistant', 'runId': 'r2', 'text': '\n**Проверяю** тесты\nвторая строка ' + 'я' * 200}]}
        proc = type('P', (), {'stdout': json.dumps(data), 'stderr': '', 'returncode': 0})()
        with patch('subprocess.run', return_value=proc):
            step = bridge.current_step()
        self.assertEqual(step, 'Проверяю тесты')
        data['thread']['status'] = 'completed'
        proc.stdout = json.dumps(data)
        with patch('subprocess.run', return_value=proc):
            self.assertIsNone(bridge.current_step())
        with patch('subprocess.run', side_effect=OSError('no t3')):
            self.assertIsNone(bridge.current_step())

    def test_private_status_appears_early_and_groups_keep_old_threshold(self):
        group = {'chat': {'id': -5, 'type': 'supergroup', 'title': 'G'}, 'message_id': 7}
        guest = {'chat': {'id': 1, 'type': 'private'}, 'message_id': 7, 'guest_query_id': 'q'}
        with patch.object(bridge, 'PROGRESS_AFTER', 60), patch.object(bridge, 'FLOW_PROGRESS_AFTER', 28), \
             patch.dict(bridge.tglib.CONFIG, {'flow_enabled': True}):
            self.assertEqual(bridge.progress_delay(self.msg), 12)
            self.assertEqual(bridge.progress_delay(group), 28)
            self.assertEqual(bridge.progress_delay(guest), 28)
        with patch.object(bridge, 'PROGRESS_AFTER', 60), patch.dict(bridge.tglib.CONFIG, {'flow_enabled': False}):
            self.assertEqual(bridge.progress_delay(self.msg), 12)
            self.assertEqual(bridge.progress_delay(group), 60)
        with patch.object(bridge, 'PROGRESS_AFTER', 60), patch.dict(
                bridge.tglib.CONFIG, {'flow_enabled': False, 'progress_private_after_sec': 15}):
            self.assertEqual(bridge.progress_delay(self.msg), 15)
        with patch.object(bridge, 'PROGRESS_AFTER', 10), patch.dict(bridge.tglib.CONFIG, {'flow_enabled': False}):
            self.assertEqual(bridge.progress_delay(self.msg), 10)  # общий порог ниже личного: берём меньший
        with patch.object(bridge, 'PROGRESS_AFTER', 0), patch.dict(bridge.tglib.CONFIG, {'flow_enabled': False}):
            self.assertEqual(bridge.progress_delay(self.msg), 0)  # выключено целиком

    def test_private_progress_value_falls_back_on_garbage(self):
        for bad in (0, -1, 'x', None, True, 9999):
            with patch.dict(bridge.tglib.CONFIG, {'progress_private_after_sec': bad}):
                self.assertEqual(bridge.private_progress_after(), bridge.PRIVATE_PROGRESS_DEFAULT)

    def test_stage_shows_in_private_status_only(self):
        group = {'chat': {'id': -5, 'type': 'supergroup', 'title': 'G'}, 'message_id': 7}
        with tempfile.TemporaryDirectory() as tmp, patch.object(stage_channel, 'STAGE_DIR', Path(tmp)), \
             patch.object(bridge, 'master_route', return_value='thr-1'), \
             patch.object(bridge, 'current_step', return_value='шаг из T3') as step:
            private = bridge.Progress(self.msg, '1:7')
            self.assertIn('шаг из T3', private.text())  # этапа нет - прежнее поведение
            stage_channel.write_stage('thr-1', 'читаю код')
            text = private.text()
            self.assertTrue(text.endswith('\nчитаю код'), text)
            self.assertEqual(private.shown_stage, 'читаю код')
            step.reset_mock()
            self.assertNotIn('читаю код', bridge.Progress(group, '-5:7').text())
            step.assert_not_called()
            # этап, записанный до начала запроса, не показывается
            old = bridge.Progress(self.msg, '1:8')
            old.started = time.time() + 5
            self.assertIn('шаг из T3', old.text())

    def test_stage_change_triggers_edit_after_min_gap(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(stage_channel, 'STAGE_DIR', Path(tmp)), \
             patch.object(bridge, 'master_route', return_value='thr-1'):
            progress = bridge.Progress(self.msg, '1:7')
            now = time.time()
            progress.last_tick = now
            stage_channel.write_stage('thr-1', 'жду делегата')
            self.assertFalse(progress._stage_changed(now + 1))
            self.assertTrue(progress._stage_changed(now + bridge.STAGE_MIN_GAP + 1))
            progress.shown_stage = 'жду делегата'
            self.assertFalse(progress._stage_changed(now + bridge.STAGE_MIN_GAP + 1))

    def test_stage_failure_does_not_break_status(self):
        with patch.object(bridge, 'master_route', side_effect=OSError('no config')), \
             patch.object(bridge, 'current_step', return_value='шаг из T3'):
            self.assertIn('шаг из T3', bridge.Progress(self.msg, '1:7').text())

    def test_private_status_message_sent_once_and_edited_into_final(self):
        # статус не ждёт общего порога: при progress_after=60 личка получает заглушку по личному порогу
        with patch.object(bridge, 'progress_delay', return_value=0.1):
            api = self.run_work('итог', delay=0.4, after=60)
        self.assertEqual(len(api.of('sendMessage')), 1)
        self.assertTrue(api.of('sendMessage')[0]['text'].startswith('⏳ работаю…'))
        self.assertEqual(api.of('editMessageText')[-1]['text'], 'итог')
        self.assertTrue(all(e['message_id'] == 101 for e in api.of('editMessageText')))

    def test_format_elapsed(self):
        self.assertEqual(bridge.format_elapsed(59), '59 с')
        self.assertEqual(bridge.format_elapsed(125), '2 мин 05 с')




class DurableInputTests(unittest.TestCase):
    def setUp(self):
        import threading
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.box = Outbox(Path(self.tmp.name) / 'outbox.sqlite')
        for target, value in [('PENDING_FILE', Path(self.tmp.name) / 'pending.json'),
                              ('PROGRESS_AFTER', 0), ('Outbox', lambda: self.box)]:
            mock = patch.object(bridge, target, value)
            mock.start(); self.addCleanup(mock.stop)
        self.msg = {'chat': {'id': -8, 'type': 'group', 'title': 'G'}, 'message_id': 11,
                    'voice': {'file_id': 'voice-file', 'file_unique_id': 'voice'}}

    def test_input_saved_before_preparation_and_duplicate_update_ignored(self):
        self.enterContext(patch.dict(tglib.CONFIG, allow_groups=True))
        with patch.dict(bridge.BOT, username='bot'), patch('tglib.remember_chat'), \
             patch.object(bridge, 'mentions_bot', return_value=True), \
             patch.object(bridge, 'acknowledge'), patch('threading.Thread') as worker:
            msg = {**self.msg, 'from': {'id': tglib.OWNER_ID}}
            bridge.handle(msg); bridge.handle(msg)
            saved = bridge.load_pending()['-8:11']
            self.assertEqual(saved['input']['voice']['file_id'], 'voice-file')
            self.assertEqual(saved['stage'], 'preparing')
            self.assertEqual(sum(1 for c in worker.call_args_list if c.kwargs.get('target') is bridge.work), 1)
            self.assertEqual(bridge.PENDING_FILE.stat().st_mode & 0o777, 0o600)

    def test_reconciled_failed_run_is_preserved_without_resend_or_false_delivery(self):
        bridge.persist_input('-8:11', self.msg, '', 'prepared')
        bridge.pending_update('-8:11', stage='accepted', run_id='failed-run')
        self.assertEqual(bridge.pending_count(), 1)
        bridge.pending_update('-8:11', stage='reconciled',
                              resolution='request completed in linked research task')
        before = bridge.load_pending()
        with patch('threading.Thread') as worker:
            bridge.recover_pending()
            worker.assert_not_called()
        self.assertEqual(bridge.pending_count(), 0)
        self.assertEqual(bridge.load_pending(), before)
        self.assertFalse(self.box.is_sent('failed-run'))
        self.assertEqual(before['-8:11']['input'], self.msg)

    def test_restart_before_send_resumes_saved_prompt_after_send_never_resends(self):
        bridge.persist_input('-8:11', self.msg, '', 'prepared')
        with patch('threading.Thread') as worker:
            bridge.recover_pending()
            self.assertEqual(worker.call_args.kwargs['args'][-1], 'prepared')
        bridge.pending_update('-8:11', stage='submitting')
        with patch('threading.Thread') as worker:
            bridge.recover_pending(); worker.assert_not_called()
        bridge.pending_update('-8:11', stage='accepted', run_id='r')
        with patch('threading.Thread') as worker:
            bridge.recover_pending(); worker.assert_not_called()
        self.assertEqual(self.box.route('r'), self.msg)
        self.assertIn('-8:11', bridge.load_pending())

    def test_failed_preparation_remains_saved_without_automatic_requeue(self):
        bridge.persist_input('-8:11', self.msg, 'original')
        bridge.pending_update('-8:11', diagnostic='worker_failed: reconcile before retry')
        with patch('threading.Thread') as worker:
            bridge.recover_pending()
            worker.assert_not_called()
        saved = bridge.load_pending()['-8:11']
        self.assertEqual(saved['input'], self.msg)
        self.assertTrue(saved['diagnostic'].startswith('receipt_unknown'))

    def test_control_message_during_preparation_preserves_order(self):
        import threading
        entered, release = threading.Event(), threading.Event()
        sent = []
        def prepare(msg, text):
            if msg['message_id'] == 11:
                entered.set(); release.wait(3)
            return text, [], []
        def ask(prompt):
            sent.append(prompt)
            return None, 'r' + str(len(sent))
        second = {**self.msg, 'message_id': 12}
        bridge.persist_input('-8:11', self.msg, 'original')
        with patch.object(bridge, 'prepare', prepare), patch.object(bridge, 'ask_master', ask):
            first = threading.Thread(target=bridge.work, args=(self.msg, 'original', '-8:11'))
            first.start(); self.assertTrue(entered.wait(2))
            bridge.persist_input('-8:12', second, 'cancel')
            last = threading.Thread(target=bridge.work, args=(second, 'cancel', '-8:12'))
            last.start()
            time.sleep(.15); self.assertEqual(sent, [])
            release.set(); first.join(3); last.join(3)
            self.assertFalse(first.is_alive() or last.is_alive())
        self.assertIn('original', sent[0]); self.assertIn('cancel', sent[1])
        self.assertEqual({x['stage'] for x in bridge.load_pending().values()}, {'accepted'})

    def test_late_final_keeps_group_reply_route_across_restart_and_dedup(self):
        self.box.register_route('late', self.msg)
        event = {'runId': 'late', 'status': 'completed', 'text': 'Ответ группе'}
        with patch('notify.Outbox', return_value=Outbox(self.box.path)), patch('tglib.deliver_part') as send:
            self.box.enqueue(event, 0)
            self.assertTrue(deliver_due(self.box))
            self.box.enqueue(event, 0)
            self.assertFalse(deliver_due(Outbox(self.box.path)))
            self.assertEqual(send.call_count, 1)
            self.assertEqual(send.call_args.args[1]['chat_id'], -8)
            self.assertEqual(send.call_args.args[1]['reply_parameters']['message_id'], 11)

    def test_old_request_resolved_suppressed_new_request_delivered_privately(self):
        event = {'runId': 'request:q', 'requestId': 'q', 'originRunId': 'r',
                 'threadId': bridge.MASTER, 'status': 'waiting', 'text': 'Новый вопрос'}
        proc = type('P', (), {'stdout': json.dumps({'requests': []}), 'returncode': 0})()
        with patch('subprocess.run', return_value=proc), patch('notify.Outbox', return_value=self.box):
            self.assertEqual(notification_plan(event), [])
            proc.stdout = json.dumps({'requests': [event]})
            plan = notification_plan(event)
        self.assertEqual(plan[0]['data']['chat_id'], tglib.OWNER_ID)
        self.assertIn('Новый вопрос', plan[0]['data']['text'])

    def test_nonwait_cli_receipt_is_used_without_wait_flag(self):
        proc = type('P', (), {'stdout': json.dumps({'runId': 'r', 'status': 'queued', 'delivery': 'queued'}), 'stderr': '', 'returncode': 0})()
        with patch('subprocess.run', return_value=proc) as call:
            self.assertEqual(bridge.ask_master('input'), (None, 'r'))
        self.assertNotIn('--wait', call.call_args.args[0])


class UnknownReceiptTests(unittest.TestCase):
    setUp = DurableInputTests.setUp
    def test_malformed_receipt_keeps_input_without_automatic_resend(self):
        bridge.persist_input('-8:11', self.msg, 'input', 'prepared')
        with patch.object(bridge, 'ask_master', return_value=('T3 недоступен', None)), \
             patch.object(bridge, 'deliver'), patch('threading.Thread') as worker:
            bridge.work(self.msg, 'input', '-8:11', 'prepared')
            saved = bridge.load_pending()['-8:11']
            self.assertEqual(saved['input'], self.msg)
            self.assertIn('receipt_unknown', saved['diagnostic'])
            bridge.recover_pending()
            worker.assert_not_called()


class LiveNotificationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.box = Outbox(Path(self.tmp.name) / 'outbox.sqlite')
        patcher = patch.object(notify, 'Outbox', lambda: self.box)
        patcher.start(); self.addCleanup(patcher.stop)
        self.msg = {'chat': {'id': 1, 'type': 'private'}, 'message_id': 9}
        self.box.register_route('live-run', self.msg)
        self.progress = {'runId': 'progress:live-run', 'originRunId': 'live-run', 'threadId': bridge.MASTER,
                         'status': 'running', 'input': 'telegram', 'text': 'Проверяю доступ.',
                         'createdAt': '2026-11-03T18:30:00Z', 'parentThreadId': None}
        self.final = {**self.progress, 'runId': 'live-run', 'status': 'completed', 'text': 'Готово.',
                      'completedAt': '2026-11-03T18:31:00Z'}

    def test_progress_uses_original_route_without_buttons(self):
        plan = notification_plan(self.progress)
        self.assertEqual(plan[0]['data']['chat_id'], 1)
        self.assertEqual(plan[0]['data']['reply_parameters']['message_id'], 9)
        self.assertNotIn('reply_markup', plan[0]['data'])

    def test_progress_never_leaks_private_text_into_group(self):
        self.box.register_route('group-run', {'chat': {'id': -9, 'type': 'group'}, 'message_id': 8})
        event = {**self.progress, 'runId': 'progress:group-run', 'originRunId': 'group-run'}
        plan = notification_plan(event)
        self.assertEqual(plan[0]['data']['chat_id'], -9)
        self.assertNotIn('доступ', plan[0]['data']['text'])

    def test_stale_progress_is_skipped_if_final_already_queued(self):
        self.box.enqueue(self.final, 0)
        self.assertEqual(notification_plan(self.progress), [])

    def test_final_does_not_repeat_identical_sent_commentary(self):
        self.box.enqueue(self.progress, 0)
        self.box.dispatch(lambda *a: None, notification_plan)
        self.assertEqual(notification_plan({**self.final, 'text': self.progress['text']}), [])
        self.assertTrue(notification_plan(self.final))

    def test_group_final_is_not_suppressed_by_generic_progress(self):
        self.box.register_route('group-run', {'chat': {'id': -9, 'type': 'group'}, 'message_id': 8})
        progress = {**self.progress, 'runId': 'progress:group-run', 'originRunId': 'group-run'}
        self.box.enqueue(progress, 0)
        self.box.dispatch(lambda *a: None, notification_plan)
        final = {**progress, 'runId': 'group-run', 'status': 'completed'}
        self.assertTrue(notification_plan(final))

    def test_suppressed_progress_does_not_swallow_identical_pending_final(self):
        final = {**self.final, 'text': self.progress['text']}
        self.box.enqueue(self.progress, 0)
        self.box.enqueue(final, 0)
        self.box.dispatch(lambda *a: self.make_failure('suppressed progress must not send'), notification_plan,
                          self.progress['runId'])
        self.assertTrue(notification_plan(final))
        sent = []
        self.box.dispatch(lambda *args: sent.append(args), notification_plan, 'live-run')
        self.assertEqual(len(sent), 1)

    def test_truncated_progress_does_not_swallow_full_final(self):
        text = 'Длинный полезный текст. ' * 100
        progress = {**self.progress, 'text': text}
        self.box.enqueue(progress, 0)
        self.box.dispatch(lambda *args: None, notification_plan)
        plan = notification_plan({**self.final, 'text': text})
        self.assertTrue(plan)
        self.assertGreater(len(plan[0]['data']['text']), 1500)

    def test_missing_route_retries_instead_of_posting_to_owner(self):
        with self.assertRaisesRegex(RuntimeError, 'route'):
            notification_plan({**self.progress, 'originRunId': 'missing'})

    def test_failure_final_clears_pending_via_same_run_id(self):
        failure = {**self.final, 'status': 'failed'}
        self.box.enqueue(failure, 0)
        with patch.object(bridge, 'Outbox', lambda: self.box), \
             patch.object(bridge, 'load_pending', return_value={'1:9': {'stage':'accepted','run_id':'live-run'}}):
            self.assertEqual(bridge.pending_count(), 1)
            self.box.dispatch(lambda *a: None, notification_plan)
            self.assertEqual(bridge.pending_count(), 0)

    def test_terminal_failure_after_master_rotation_uses_saved_route(self):
        config = {'live_thread_events': True, 'live_since': '2026-11-03T00:00:00Z'}
        failed = {**self.final, 'threadId': 'retired', 'status': 'failed'}
        self.assertTrue(accept(failed, config, '2026-11-02T00:00:00Z', self.box))
        self.assertFalse(accept({**failed, 'runId': 'unknown'}, config, '2026-11-02T00:00:00Z', self.box))

    def test_new_events_require_feature_flag_cutoff_and_master(self):
        config = {'live_thread_events': True, 'live_since': '2026-11-03T18:25:00Z'}
        self.assertTrue(accept(self.progress, config, '2026-11-02T00:00:00Z'))
        self.assertFalse(accept(self.progress, {}, '2026-11-02T00:00:00Z'))
        self.assertFalse(accept({**self.progress,'threadId':'other'}, config, '2026-11-02T00:00:00Z'))
        self.assertFalse(accept({**self.progress,'createdAt':'2026-11-03T18:20:00Z'}, config, '2026-11-02T00:00:00Z'))


class RetryCeilingTests(unittest.TestCase):
    """потолок повторов доставки."""
    def setUp(self):
        self.box = Outbox(Path(tempfile.mkdtemp(dir=_ACTIONS.name)) / 'ceiling.sqlite')
        self.final = {'runId': 'r1', 'originRunId': 'r1', 'threadId': 't', 'title': 'Точи', 'status': 'completed',
                      'text': 'ответ', 'input': 'telegram'}

    def make_failure(self, event, age):
        self.box.enqueue(event, delay=0)
        with self.assertRaises(RuntimeError):
            self.box.dispatch(lambda *a: None, lambda e: (_ for _ in ()).throw(RuntimeError('no route')))
        with self.box.connect() as db:
            db.execute('UPDATE deliveries SET first_error=? WHERE run_id=?', (time.time() - age, event['runId']))

    def test_fresh_failure_is_not_expired(self):
        self.make_failure(self.final, 30)
        self.assertEqual(self.box.expired(600), [])

    def test_old_failure_sends_plain_message_and_notes_master(self):
        self.make_failure(self.final, 700)
        sent, notes = [], []
        with patch.object(tglib, 'deliver_part', lambda m, d: sent.append((m, d))), \
             patch('subprocess.run', lambda *a, **k: notes.append(k['input'])):
            notify.fallback_expired(self.box, {'delivery_fallback_after': 600})
            notify.fallback_expired(self.box, {'delivery_fallback_after': 600})  # повтор не дублирует
        self.assertEqual(len(sent), 1)
        self.assertIn('ответ', json.dumps(sent[0][1], ensure_ascii=False))
        self.assertEqual(sent[0][1].get('chat_id', tglib.OWNER_ID), tglib.OWNER_ID)
        self.assertEqual(len(notes), 1)
        self.assertIn('r1', notes[0])
        with self.box.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM deliveries WHERE run_id='r1'").fetchone()[0], 'fallback_sent')

    def test_progress_is_dropped_without_message(self):
        self.make_failure({**self.final, 'runId': 'progress:r1', 'status': 'running'}, 700)
        sent = []
        with patch.object(tglib, 'deliver_part', lambda m, d: sent.append(m)):
            notify.fallback_expired(self.box, {'delivery_fallback_after': 600})
        self.assertEqual(sent, [])
        with self.box.connect() as db:
            self.assertEqual(db.execute("SELECT status FROM deliveries").fetchone()[0], 'dropped')

    def test_disabled_without_flag(self):
        self.make_failure(self.final, 3600)
        with patch.object(tglib, 'deliver_part', lambda m, d: (_ for _ in ()).throw(AssertionError('sent'))):
            notify.fallback_expired(self.box, {})


class CompactPromptTests(unittest.TestCase):
    """блоки обёртки переносятся в AGENTS.md по списку compact_prompt."""
    BLOCKS = ['reply_copy', 'style', 'questions', 'fast_dialog', 'buttons']

    def prompt(self, blocks, **msg):
        reply = {'message_id': 3, 'from': {'id': bridge.BOT['id']}, 'text': 'старое сообщение бота', 'entities': [{'type': 'bold'}]}
        message = {'chat': {'id': 1, 'type': 'private'}, 'message_id': 9, 'reply_to_message': reply, **msg}
        with patch.dict(tglib.CONFIG, {'compact_prompt': blocks, 'fast_dialog': True, 'flow_enabled': True}):
            return bridge.build_prompt(message, 'ответ', [], [])

    def test_default_keeps_all_blocks_and_full_reply_copy(self):
        text = self.prompt([])
        for needle in ('Вопросы задавай здесь', 'Быстрый диалог', '[[choices:', 'Полный исходный reply', 'Пиши для читателя без контекста'):
            self.assertIn(needle, text)

    def test_compact_blocks_removed_and_reply_pointer_kept(self):
        text = self.prompt(self.BLOCKS)
        for needle in ('Вопросы задавай здесь', 'Быстрый диалог', '[[choices:', 'Полный исходный reply (', 'Пиши для читателя без контекста', '"entities"'):
            self.assertNotIn(needle, text)
        self.assertIn('старое сообщение бота', text)  # короткая цитата остаётся
        self.assertIn('tg-flow input --input-id 111:1:9', text)
        self.assertIn('AGENTS.md', text)
        self.assertLess(len(text), len(self.prompt([])) - 1500)

    def test_each_block_is_independent(self):
        self.assertNotIn('Быстрый диалог', self.prompt(['fast_dialog']))
        self.assertIn('Вопросы задавай здесь', self.prompt(['fast_dialog']))
        self.assertNotIn('[[choices:', self.prompt(['buttons']))

    def test_group_rules_survive_compaction(self):
        text = self.prompt(self.BLOCKS, chat={'id': -5, 'type': 'group', 'title': 'Г'})
        self.assertIn('--chat -5 --reply 9', text)
        self.assertIn('общий чат', text)


class InputCopyTests(unittest.TestCase):
    def test_copy_saved_only_for_compact_reply_and_readable(self):
        import flow_store
        path = Path(tempfile.mkdtemp(dir=_ACTIONS.name)) / 'flow.sqlite'
        msg = {'chat': {'id': 1, 'type': 'private'}, 'message_id': 9,
               'reply_to_message': {'message_id': 3, 'text': 'полный текст', 'entities': [1]}}
        with patch.object(flow_store.FlowStore.__init__, '__defaults__', (path,)):
            with patch.dict(tglib.CONFIG, {'flow_enabled': True, 'compact_prompt': []}):
                bridge.save_input_copy(msg, 'т')
            store = flow_store.FlowStore(path)
            with store.connect() as db:
                self.assertIsNone(db.execute('SELECT 1 FROM flow_events').fetchone())
            with patch.dict(tglib.CONFIG, {'flow_enabled': True, 'compact_prompt': ['reply_copy']}):
                bridge.save_input_copy(msg, 'т')
                bridge.save_input_copy({**msg, 'reply_to_message': None}, 'т')
            with store.connect() as db:
                rows = db.execute('SELECT identity, payload FROM flow_events').fetchall()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['identity'], 'copy:111:1:9')
            self.assertEqual(json.loads(rows[0]['payload'])['reply']['entities'], [1])


class AllowlistTests(unittest.TestCase):
    def setUp(self):
        self.config = {'delivery_allowlist': True, 'exclude_thread_ids': ['worker']}
        self.base = {'runId': 'r', 'status': 'completed', 'text': 'итог', 'completedAt': '2026-11-10T00:00:00Z'}
        tglib.CONFIG['master_thread'] = 'test-master'

    def ok(self, **event):
        return accept({**self.base, **event}, self.config, '2026-11-02T00:00:00Z')

    def test_master_thread_and_telegram_replies_pass(self):
        self.assertTrue(self.ok(threadId='test-master', input='telegram'))
        self.assertTrue(self.ok(threadId='any-thread-not-in-lists', input='telegram'))
        self.assertTrue(self.ok(threadId='worker', input='telegram'))  # исключения не мешают ответу на Telegram

    def test_other_top_level_threads_do_not_pass(self):
        self.assertFalse(self.ok(threadId='new-worker-nobody-excluded', input='user'))
        self.assertFalse(self.ok(threadId='worker', input='user'))

    def test_old_history_replayed_after_restart_is_skipped(self):
        self.config['delivery_allowlist_since'] = '2026-11-10T06:30:00Z'
        self.assertFalse(self.ok(threadId='worker', input='telegram', completedAt='2026-11-08T22:34:10Z'))
        self.assertTrue(self.ok(threadId='worker', input='telegram', completedAt='2026-11-10T06:40:00Z'))

    def test_without_flag_old_exclude_behavior(self):
        self.config = {'exclude_thread_ids': ['worker']}
        self.assertTrue(self.ok(threadId='new-worker-nobody-excluded', input='user'))
        self.assertFalse(self.ok(threadId='worker', input='telegram'))



class GuestDelegatedDeliveryTests(unittest.TestCase):
    setUp = DeliveryTests.setUp
    tearDown = DeliveryTests.tearDown

    def test_completion_follows_initial_edit_with_its_own_receipt(self):
        origin = {**self.event, 'runId': 'guest-origin', 'input': 'telegram', 'text': 'Взял в работу'}
        done = {**self.event, 'runId': 'guest-completion', 'input': 'system', 'text': 'Итог воркера',
                'completionOriginRunId': origin['runId']}
        guest = {'chat': {'id': -7, 'type': 'guest'}, 'message_id': 5, 'guest_query_id': 'query'}
        self.box.register_route('legacy-guest', guest)
        self.assertIsNone(notify.completion_route(self.box, 'legacy-guest'))
        self.box.register_route(origin['runId'], {**guest, 'guest_inline_message_id': 'inline'})
        config = {'delegated_private_since': '2026-11-01'}
        self.assertTrue(accept(done, config, '2026-11-01', self.box))
        self.box.enqueue(done, 0)
        self.box.enqueue(origin, 0)
        with patch('notify.Outbox', return_value=self.box), patch.dict(tglib.CONFIG, {'rich_replies': False}), \
             patch('tglib.call', return_value=True) as api:
            self.assertFalse(deliver_due(self.box))  # итог уже пришёл, промежуточный ещё не доставлен
            api.assert_not_called()
            self.assertTrue(deliver_due(self.box))
            self.box.postpone(done['runId'], 0)
            self.assertTrue(deliver_due(self.box))
            self.assertFalse(deliver_due(self.box))
        self.assertEqual([(c.args[0], c.args[1]['inline_message_id'], c.args[1]['text'])
                          for c in api.call_args_list],
                         [('editMessageText', 'inline', 'Взял в работу'),
                          ('editMessageText', 'inline', 'Итог воркера')])
        self.assertEqual(self.box.sent_run_ids(), {origin['runId'], done['runId']})


class ServiceFinalTests(unittest.TestCase):
    """Текстовый финал служебного хода мастера уходит владельцу, если мастер не вызвал tg-send."""

    def setUp(self):
        import sqlite3
        from contextlib import contextmanager
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'state.sqlite'
        db = sqlite3.connect(self.path)
        db.execute('CREATE TABLE orchestration_v2_projection_turn_items (run_id TEXT, type TEXT, payload_json TEXT)')
        db.commit()
        db.close()

        @contextmanager
        def projection():
            con = sqlite3.connect(self.path)
            con.row_factory = sqlite3.Row
            try:
                yield con
            finally:
                con.close()
        retired = Path(self.tmp.name) / 'retired.json'
        retired.write_text(json.dumps({'old-master': 'signature'}))
        self.stamps = []   # квитанции tg-send: время отправок в личку владельца
        self.patches = [patch('notify.projection', projection), patch.dict(tglib.CONFIG, {'master_thread': 'test-master'}),
                        patch('notify.RETIRED_MASTERS', retired), patch('notify.tg_send_stamps', lambda *_a, **_k: self.stamps)]
        for item in self.patches:
            item.start()
        self.config = {'delivery_allowlist': True, 'master_telegram_only': True, 'exclude_thread_ids': [],
                       'delegated_private_since': '2026-11-01', 'service_finals_since': '2026-12-02T18:00:00Z'}
        self.event = {'runId': 'svc', 'threadId': 'test-master', 'status': 'completed', 'input': 'system',
                      'parentThreadId': None, 'completedAt': '2026-12-02T19:00:00Z', 'text': 'Пришло письмо от магазина'}

    def tearDown(self):
        for item in self.patches:
            item.stop()
        self.tmp.cleanup()

    def add(self, run, kind, **payload):
        import sqlite3
        db = sqlite3.connect(self.path)
        db.execute('INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?)', (run, kind, json.dumps(payload)))
        db.commit()
        db.close()

    def ok(self, **event):
        self.sent = {**self.event, **event}
        return accept(self.sent, self.config, '2026-11-02T00:00:00Z', Outbox(Path(self.tmp.name) / 'delivery.sqlite'))

    def test_mail_final_without_tg_send_is_delivered_without_title(self):
        self.add('svc', 'user_message', text='[Служебное: письмо на one@example.com от two@example.com, категория A — Точи отвечает сам]', createdBy='agent')
        self.add('svc', 'command_execution', input='grep -rn Образец ~/kb')
        self.assertTrue(self.ok(title='Точи · Telegram · 02.12'))
        self.assertTrue(self.sent['serviceFinal'])
        with patch.dict(tglib.CONFIG, {'rich_replies': False}):
            plan = notification_plan(self.sent)
        self.assertEqual([part['data']['chat_id'] for part in plan], [tglib.OWNER_ID])
        self.assertNotIn('Точи · Telegram', json.dumps(plan, ensure_ascii=False))
        self.assertIn('Пришло письмо от магазина', json.dumps(plan, ensure_ascii=False))

    def test_tg_send_ack_and_marker_of_sent_message_stay_silent(self):
        self.add('svc', 'user_message', text='[Служебное: письмо на one@example.com от two@example.com, категория B]', createdBy='agent')
        self.assertFalse(self.ok(text='[[ack]]'))
        marked = 'Полный ответ уже ушёл и в Telegram (message_id=42), дублирую здесь'
        self.assertTrue(self.ok(text=marked))     # одной пометки в тексте мало: мастер за полчаса ничего не отправлял
        self.stamps = [time.time() - 60]
        with patch('notify.tg_send_message_ids', lambda *_a, **_k: {41}):
            self.assertTrue(self.ok(text=marked))     # мастер что-то отправлял, но не сообщение 42: финал уходит
        with patch('notify.tg_send_message_ids', lambda *_a, **_k: {42}):
            self.assertFalse(self.ok(text=marked))    # есть квитанция именно на 42: это пометка, а не новость
        with patch('notify.tg_send_message_ids', side_effect=OSError('нет базы')):
            self.assertTrue(self.ok(text=marked))     # квитанции не читаются: пометке не верим
        with patch('notify.tg_send_message_ids', lambda *_a, **_k: {42}):
            # Номер прежнего сообщения, упомянутый по делу, новый финал не гасит.
            self.assertTrue(self.ok(text='Нужен твой ответ по сообщению message_id=42'))
            # Названы два отправленных сообщения, квитанция есть на одно: пометке не верим.
            self.assertTrue(self.ok(text='Отправил итог (message_id=42) и отправил файл (message_id=43)'))
            self.assertFalse(self.ok(text='Отправил итог в Telegram (`message_id=42`), продолжаю'))
        unnamed = 'Итог уже ушёл владельцу в Telegram, здесь копия'
        self.assertFalse(self.ok(text=unnamed))       # номер не назван: хватает отправки мастера за полчаса
        self.stamps = []
        self.assertTrue(self.ok(text=unnamed))
        self.add('svc', 'command_execution', input="~/tg-chief/tg-send - <<'EOF'\nтекст\nEOF", exitCode=0,
                 startedAt='2026-12-02T18:59:00Z', completedAt='2026-12-02T18:59:02Z')
        self.assertTrue(self.ok())            # квитанции нет: отправка не подтверждена, финал уходит владельцу
        self.stamps = [rotation_common._stamp('2026-12-02T18:59:01Z')]          # 2026-12-02T18:59:01Z
        self.assertFalse(self.ok())           # квитанция есть: мастер уже написал сам

    def test_failed_or_merely_mentioned_tg_send_does_not_hide_the_final(self):
        self.add('svc', 'user_message', text='[Служебное: письмо на one@example.com от two@example.com, категория B]', createdBy='agent')
        self.stamps = [rotation_common._stamp('2026-12-02T16:00:01Z')]          # чья-то отправка в другое время
        for command, code in (('which tg-send || ls -la ~/tg-chief/tg-send', 0), ('echo "tg-send example"', 0),
                              ('tg-send --help | head', 0), ("~/tg-chief/tg-send - <<'EOF'\nтекст\nEOF", 1)):
            self.add('svc', 'command_execution', input=command, exitCode=code,
                     startedAt='2026-12-02T18:59:00Z', completedAt='2026-12-02T18:59:02Z')
        self.assertTrue(self.ok())

    def test_without_receipt_base_the_exit_code_decides(self):
        self.add('svc', 'user_message', text='[Служебное: письмо на one@example.com от two@example.com, категория B]', createdBy='agent')
        with patch('notify.tg_send_stamps', side_effect=OSError('нет базы')):
            self.assertTrue(self.ok(text='Итог уже ушёл (message_id=42)'))   # без базы пометка финал не гасит
            self.add('svc', 'command_execution', input='echo "tg-send example"', exitCode=0)
            self.assertTrue(self.ok())
            self.add('svc', 'command_execution', input="tg-send - <<'EOF'\nтекст\nEOF", exitCode=0)
            self.assertFalse(self.ok())

    def test_rotation_user_typed_and_old_runs_are_skipped(self):
        self.add('rot', 'user_message', text='[Служебное: ротация треда Точи, не сообщение владельца]', createdBy='agent')
        self.assertFalse(self.ok(runId='rot', text='Сводка читается'))
        self.add('typed', 'user_message', text='привет', createdBy='user')
        self.assertFalse(self.ok(runId='typed'))
        self.assertFalse(self.ok(runId='typed', input='user'))
        self.add('svc', 'user_message', text='[Служебное: письмо]', createdBy='agent')
        self.assertFalse(self.ok(completedAt='2026-12-02T17:59:59Z'))
        self.assertFalse(self.ok(threadId='other-thread'))
        self.assertFalse(self.ok(parentThreadId='parent'))
        del self.config['service_finals_since']
        self.assertFalse(self.ok())

    def test_delegated_completion_without_route_follows_origin_kind(self):
        self.add('mail-origin', 'user_message', text='[Служебное: письмо]', createdBy='agent')
        self.assertTrue(self.ok(runId='done-1', completionOriginRunId='mail-origin'))
        self.add('group-origin', 'user_message', text='[Telegram · группа] от владельца', createdBy='agent')
        self.assertFalse(self.ok(runId='done-2', completionOriginRunId='group-origin'))
        self.add('app-origin', 'user_message', text='[Приложение · iPhone] от владельца', createdBy='agent')
        self.assertFalse(self.ok(runId='done-3', completionOriginRunId='app-origin'))

    def test_retired_master_delivers_only_executor_results(self):
        self.add('mail-origin', 'user_message', text='[Служебное: письмо]', createdBy='agent')
        self.assertTrue(self.ok(runId='late', threadId='old-master', completionOriginRunId='mail-origin'))
        self.assertFalse(self.ok(runId='late', threadId='old-master'))
        self.assertFalse(self.ok(runId='late', threadId='stranger', completionOriginRunId='mail-origin'))
        with patch('notify.RETIRED_MASTERS', Path(self.tmp.name) / 'missing.json'):
            self.assertFalse(self.ok(runId='late', threadId='old-master', completionOriginRunId='mail-origin'))

    def test_notification_run_without_input_and_broken_database(self):
        self.assertTrue(self.ok(runId='notif-only', input=None))
        with patch('notify.projection', side_effect=OSError('no db')):
            self.assertFalse(self.ok(runId='notif-only', input=None))


if __name__ == '__main__':
    unittest.main()
