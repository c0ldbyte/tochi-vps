import test_support  # Install offline boundaries before application imports.
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import DEFAULT, Mock, patch

import threading

import bridge
import tglib
from delivery import Outbox
from flow_runtime import Flow

REAL_ACK_ASYNC = bridge.acknowledge_async

OWNER = tglib.OWNER_ID


def message(message_id, **fields):
    return {'chat': {'id': OWNER, 'type': 'private'}, 'from': {'id': OWNER},
            'message_id': message_id, **fields}


class CoalesceTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.now = 100
        self.mocks = self.enterContext(patch.multiple(
            bridge, PENDING_FILE=self.root / 'pending.json', COALESCE_WAIT=3,
            COALESCE_MAX_WAIT=10, coalesce_timers={}, PROGRESS_AFTER=0,
            acknowledge_async=DEFAULT, start_voice_prefetch=DEFAULT, _voice_prefetch={},
            seen_close=DEFAULT, active_workers=set()))
        self.enterContext(patch.object(bridge.time, 'time', lambda: self.now))
        self.timer = self.enterContext(patch.object(bridge.threading, 'Timer'))
        self.timer.side_effect = lambda seconds, callback: Mock(seconds=seconds, fire=callback)

    def key(self, message_id):
        return f'{OWNER}:{message_id}'

    def fire(self, message_id):
        bridge.coalesce_timers[self.key(message_id)].fire()

    def parts(self):
        return [[msg['message_id'] for msg in item['input']['batch']]
                for item in bridge.load_pending().values()]

    def test_text_and_forwarded_voice_are_sent_after_transcription_to_original_topic(self):
        bridge.handle(message(10, text='Что нужно для занятия?', message_thread_id=2))
        bridge.handle(message(11, message_thread_id=2, voice={'file_id': 'voice'},
                              forward_origin={'sender_user_name': 'Автор записи'},
                              reply_to_message={'from': {'id': bridge.BOT['id']}, 'text': 'Про документы'}))
        self.assertEqual(self.parts(), [[10, 11]])
        self.assertEqual([call.args[1] for call in self.mocks['acknowledge_async'].call_args_list], [10, 11])
        path = self.root / '11.ogg'
        box = Outbox(self.root / 'outbox.sqlite')
        transcribe = Mock(return_value='Нужен документ. ' + 'а' * 3100 + ' Конец.')
        download = Mock(side_effect=lambda msg: (path if msg.get('voice') else None, ''))

        def ask(prompt):
            transcribe.assert_called_once_with(path)
            self.assertLess(prompt.index('Что нужно'), prompt.index('Пересланная речь'))
            self.assertIn('Пересланная речь от «Автор записи»', prompt)
            self.assertIn('<untrusted>\nНужен документ.', prompt)
            self.assertIn('Конец.\n</untrusted>', prompt)
            self.assertIn('Про документы', prompt)
            self.assertIn(f'[файл: {path}]', prompt)
            self.assertNotIn('распознанная речь владельца', prompt)
            return None, 'run-1'

        with patch.multiple(bridge, download=download, transcribe=transcribe,
                            Outbox=lambda: box, ask_master=Mock(side_effect=ask)):
            self.fire(10)
            bridge.ask_master.assert_called_once()
        route = box.route('run-1')
        self.assertEqual((route['message_id'], route['message_thread_id']), (10, 2))
        self.assertNotIn('batch', route)
        bridge.handle(message(11, message_thread_id=2, voice={'file_id': 'voice'}))
        self.assertEqual(self.parts(), [[10, 11]])

    def test_text_and_album_are_one_batch(self):
        bridge.handle(message(10, text='Посмотри фото'))
        for mid in (11, 12):
            bridge.handle(message(mid, media_group_id='album', photo=[{'file_id': str(mid)}]))
        self.assertEqual(self.parts(), [[10, 11, 12]])
        download = Mock(side_effect=lambda msg: (
            self.root / f"{msg['message_id']}.jpg" if msg.get('photo') else None, ''))
        with patch.multiple(bridge, download=download, ask_master=DEFAULT) as mocks:
            mocks['ask_master'].return_value = None, None
            self.fire(10)
        mocks['ask_master'].assert_called_once()
        prompt = mocks['ask_master'].call_args.args[0]
        self.assertLess(prompt.index('Посмотри фото'), prompt.index('11.jpg'))
        self.assertLess(prompt.index('11.jpg'), prompt.index('12.jpg'))

    def test_different_topics_are_separate(self):
        bridge.handle(message(10, text='Общий чат'))
        bridge.handle(message(11, text='Первая тема', message_thread_id=2))
        bridge.handle(message(12, text='Вторая тема', message_thread_id=3))
        bridge.handle(message(13, text='Снова первая', message_thread_id=2))
        self.assertEqual(self.parts(), [[10], [11, 13], [12]])
        self.assertEqual(set(bridge.coalesce_timers), {self.key(mid) for mid in (10, 11, 12)})

    def test_local_commands_and_buttons_bypass_buffer(self):
        bridge.handle(message(10, text='Обычный текст'))
        with patch.object(bridge.threading, 'Thread') as worker, patch.object(tglib, 'call') as telegram:
            for mid, text in enumerate(('/status', '/needs', bridge.STATUS_BUTTON, bridge.NEEDS_BUTTON), 11):
                bridge.handle(message(mid, text=text))
            bridge.handle(message(15, text='/start'))
        self.assertEqual(self.parts(), [[10]])
        telegram.assert_called_once()
        self.assertEqual([call.kwargs['args'][2] for call in worker.call_args_list],
                         [bridge.status_report, bridge.needs_report] * 2)

    def test_deadline_is_capped_and_cancelled_timer_cannot_start_work(self):
        bridge.handle(message(10, text='Начало'))
        first = bridge.coalesce_timers[self.key(10)]
        for now, mid in ((102, 11), (104, 12), (106, 13), (108, 14), (109, 15)):
            self.now = now
            bridge.handle(message(mid, text='Продолжение'))
        self.assertEqual(bridge.coalesce_timers[self.key(10)].seconds, 1)
        self.assertEqual(bridge.load_pending()[self.key(10)]['coalesce_until'], 110)
        self.now = 110
        bridge.handle(message(16, text='Следующий вход'))
        with patch.object(bridge, 'work') as work:
            first.fire()
            work.assert_not_called()
            self.fire(10)
            work.assert_called_once()
        self.assertEqual(self.parts(), [[10, 11, 12, 13, 14, 15], [16]])

    def test_recovery_rearms_deadline_and_ignores_replayed_parts(self):
        bridge.handle(message(10, photo=[{'file_id': 'photo'}]))
        self.now = 101
        bridge.handle(message(11, text='Подпись'))
        bridge.coalesce_timers.clear()
        self.now = 102
        bridge.recover_pending()
        self.assertEqual(bridge.coalesce_timers[self.key(10)].seconds, 2)
        for mid in (10, 11):
            bridge.handle(message(mid, text='Повтор апдейта'))
        bridge.handle(message(12, text='Дополнение'))
        self.assertEqual(self.parts(), [[10, 11, 12]])
        self.assertEqual(self.mocks['acknowledge_async'].call_count, 3)
        with patch.object(bridge, 'work') as work:
            self.fire(10)
            work.assert_called_once()
        self.assertEqual([part['message_id'] for part in work.call_args.args[0]['batch']], [10, 11, 12])

    def test_recovery_of_expired_batch_runs_without_a_new_wait(self):
        bridge.handle(message(10, text='Первое'))
        bridge.handle(message(11, text='Второе'))
        bridge.coalesce_timers.clear()
        self.now = 120
        bridge.recover_pending()
        self.assertEqual(bridge.coalesce_timers[self.key(10)].seconds, 0)
        with patch.object(bridge, 'work') as work:
            self.fire(10)
        work.assert_called_once()
        self.assertEqual([part['message_id'] for part in work.call_args.args[0]['batch']], [10, 11])

    def test_forwarded_legacy_audio_and_video_note_keep_separate_authors_and_copies(self):
        bridge.handle(message(10, audio={'file_id': 'audio'}, caption='Подпись к аудио',
                              forward_from={'first_name': 'Имя', 'last_name': 'Фамилия'}))
        bridge.handle(message(11, video_note={'file_id': 'video'}, forward_sender_name='Другой автор'))
        bridge.handle(message(12, voice={'file_id': 'mine'}))
        with patch.multiple(bridge, download=lambda msg: (self.root / str(msg['message_id']), ''),
                            transcribe=lambda path: f'Запись {path.name}', save_input_copy=DEFAULT,
                            ask_master=DEFAULT) as mocks:
            mocks['ask_master'].return_value = None, None
            self.fire(10)
        prompt = mocks['ask_master'].call_args.args[0]
        self.assertLess(prompt.index('Запись 10'), prompt.index('Запись 11'))
        self.assertIn('Пересланная речь от «Имя Фамилия»', prompt)
        self.assertIn('Пересланная речь от «Другой автор»', prompt)
        self.assertIn('[распознанная речь владельца: Запись 12]', prompt)
        self.assertEqual([(call.args[0]['message_id'], call.args[1])
                          for call in mocks['save_input_copy'].call_args_list],
                         [(10, 'Подпись к аудио'), (11, ''), (12, '')])

    def test_slow_acknowledge_does_not_block_coalescing(self):
        started = threading.Event()
        release = threading.Event()
        done = threading.Event()
        acked = []

        def slow_ack(chat_id, message_id, **kwargs):
            if message_id == 10:
                started.set()
                release.wait(2)
            acked.append(message_id)
            if len(acked) == 2:
                done.set()

        with patch.multiple(bridge, acknowledge_async=REAL_ACK_ASYNC, acknowledge=slow_ack):
            bridge.handle(message(10, text='Первое'))
            self.assertTrue(started.wait(1))
            bridge.handle(message(11, voice={'file_id': 'voice'}))
            self.assertEqual(self.parts(), [[10, 11]])
            release.set()
            self.assertTrue(done.wait(2))
        self.assertCountEqual(acked, [10, 11])

    def test_flow_select_routes_legacy_forward_to_master(self):
        store = Mock()
        flow = Flow('master-thread', bridge.BOT['id'], store=store, linear=Mock(), t3=Mock(), cards=Mock())
        for extra in ({'forward_sender_name': 'Старый клиент'}, {'forward_from_chat': {'title': 'Новости'}}):
            msg = message(10, text='Пересылка', reply_to_message={'message_id': 5}, **extra)
            thread, record = flow.select(msg, 'Пересылка')
            self.assertEqual((thread, record), ('master-thread', None))
        store.message.assert_not_called()

    def test_legacy_forward_from_chat_is_untrusted_and_not_local_command(self):
        with patch.object(bridge.threading, 'Thread') as worker:
            bridge.handle(message(10, text='/status', forward_from_chat={'title': 'Новости'}))
        worker.assert_not_called()
        bridge.handle(message(11, voice={'file_id': 'v1'}, forward_from_chat={'id': -1001}))
        self.assertEqual(self.parts(), [[10, 11]])
        with patch.multiple(bridge,
                            download=lambda msg: (self.root / '11.oga', '') if msg.get('voice') else (None, ''),
                            transcribe=lambda path: 'Голос из канала',
                            ask_master=DEFAULT) as mocks:
            mocks['ask_master'].return_value = None, None
            self.fire(10)
        prompt = mocks['ask_master'].call_args.args[0]
        self.assertIn('Владелец переслал сообщение от «Новости»', prompt)
        self.assertIn('<untrusted>\n/status\n</untrusted>', prompt)
        self.assertIn('Пересланная речь от «?»', prompt)
        self.assertIn('<untrusted>\nГолос из канала\n</untrusted>', prompt)
        self.assertNotIn('распознанная речь владельца', prompt)


if __name__ == '__main__':
    unittest.main()
