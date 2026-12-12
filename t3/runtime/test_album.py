import test_support  # Install offline boundaries before application imports.
"""Альбом фото (общий media_group_id) уходит мастеру одним входом."""
import threading
from tempfile import TemporaryDirectory
from pathlib import Path
import unittest
from unittest.mock import patch

import bridge
import tglib

OWNER = tglib.OWNER_ID
GROUP = {'id': -9, 'type': 'supergroup'}


def photo(message_id, group=None, **extra):
    msg = {'message_id': message_id, 'chat': GROUP, 'from': {'id': OWNER},
           'photo': [{'file_id': f'f{message_id}', 'file_unique_id': f'u{message_id}'}]}
    if group:
        msg['media_group_id'] = group
    msg.update(extra)
    return msg


class AlbumTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(tglib.CONFIG, allow_groups=True))
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for target, value in (('PENDING_FILE', Path(tmp.name) / 'pending.json'),
                              ('mentions_bot', lambda msg: True), ('album_timers', {})):
            patcher = patch.object(bridge, target, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        remember = patch.object(tglib, 'remember_chat')
        remember.start()
        self.addCleanup(remember.stop)
        self.calls, self.acks = [], []
        self.done = threading.Event()
        for target, fake in (('work', self.fake_work), ('acknowledge', lambda chat, mid: self.acks.append(mid))):
            patcher = patch.object(bridge, target, fake)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(bridge, 'ALBUM_WAIT', 0.2)
        patcher.start()
        self.addCleanup(patcher.stop)

    def fake_work(self, msg, text, key, prompt=None):
        self.calls.append((msg, text, key))
        self.done.set()

    def test_three_parts_one_work_call(self):
        bridge.handle(photo(10, 'g1'))
        bridge.handle(photo(11, 'g1', caption='Что на фото?'))
        bridge.handle(photo(12, 'g1', reply_to_message={'message_id': 3, 'from': {'id': 111}, 'text': 'старое'}))
        self.assertTrue(self.done.wait(5))
        self.assertEqual(len(self.calls), 1)
        msg, text, key = self.calls[0]
        self.assertEqual(key, f"{GROUP['id']}:10")
        self.assertEqual(text, 'Что на фото?')
        self.assertEqual([part['message_id'] for part in msg['album']], [10, 11, 12])
        self.assertEqual(msg['reply_to_message']['message_id'], 3)
        self.assertEqual(self.acks, [10])
        self.assertEqual(list(bridge.load_pending()), [key])

    def test_replayed_part_is_not_duplicated(self):
        bridge.handle(photo(10, 'g1'))
        bridge.handle(photo(11, 'g1'))
        bridge.handle(photo(11, 'g1'))
        self.assertTrue(self.done.wait(5))
        self.assertEqual([part['message_id'] for part in self.calls[0][0]['album']], [10, 11])

    def test_single_message_has_no_delay(self):
        started = []
        with patch.object(bridge.threading, 'Thread') as thread:
            thread.side_effect = lambda target, args=(), daemon=True: type(
                'T', (), {'start': lambda self: started.append(args) if target is bridge.work else None})()
            bridge.handle(photo(20))
        self.assertEqual(len(started), 1)
        self.assertEqual(started[0][2], f"{GROUP['id']}:20")
        self.assertNotIn('album', started[0][0])

    def test_prepare_downloads_every_part(self):
        msg = bridge.merge_album([photo(10, 'g1'), photo(11, 'g1')])
        bridge.pending_add(f"{GROUP['id']}:10", {'input': msg})
        with patch.object(bridge, 'download', lambda part: (test_support.PRIVATE / f"{part['message_id']}.jpg", '')):
            _, files, notes = bridge.prepare(msg, 'x')
        self.assertEqual([path.name for path in files], ['10.jpg', '11.jpg'])
        self.assertEqual(notes, [])
        prompt = bridge.build_prompt(msg, 'x', files, notes)
        self.assertEqual(prompt.count('[файл: '), 2)


if __name__ == '__main__':
    unittest.main()
