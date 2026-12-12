"""Общие проверки доставки (rotation_common): квитанции tg-send, доставленные ходы, сопоставление итога с ходами мастера."""
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import rotation_common as common

OWNER = 111


def command(text, start='10:00:00', end='10:00:02', **extra):
    return {'input': text, 'startedAt': f'2026-12-02T{start}Z', 'completedAt': f'2026-12-02T{end}Z', **extra}


def stamp(clock):
    return common._stamp(f'2026-12-02T{clock}Z')


class ToldByCommandTests(unittest.TestCase):
    def test_receipt_inside_the_command_is_the_only_proof(self):
        stamps = [stamp('10:00:01')]
        self.assertTrue(common.told_by_command(command("tg-send - <<'EOF'\nитог\nEOF"), stamps))
        self.assertTrue(common.told_by_command(command('cd /x && ~/tg-chief/tg-send --photo a.png', exitCode=0), stamps))
        # Упавшая команда и упоминание tg-send в кавычках сообщением не считаются, даже если по времени совпала чужая квитанция.
        self.assertFalse(common.told_by_command(command("tg-send - <<'EOF'\nитог\nEOF", exitCode=1), stamps))
        self.assertFalse(common.told_by_command(command('echo "tg-send example"', exitCode=0), stamps))
        self.assertTrue(common.told_by_command(command("bash -c 'tg-send итог'"), stamps))    # обёртка оболочки - тоже вызов
        self.assertFalse(common.told_by_command(command("python3 -c 'print(\"tg-send итог\")'"), stamps))
        for text in ('echo "tg-send example"', 'tg-send --help | head', "tg-send - <<'EOF'\nитог\nEOF"):
            self.assertFalse(common.told_by_command(command(text, '11:00:00', '11:00:02', exitCode=0), stamps), text)
        self.assertFalse(common.told_by_command(command('grep -n chat ~/tg-chief/tg-send'), stamps))   # квитанция чужая
        self.assertFalse(common.told_by_command({'input': 'tg-send итог', 'exitCode': 0}, stamps))                # время неизвестно

    def test_without_receipts_only_a_clean_exit_counts(self):
        self.assertTrue(common.told_by_command({'input': 'tg-send итог', 'exitCode': 0}))
        for item in ({'input': 'tg-send итог'}, {'input': 'tg-send итог', 'exitCode': 1},
                     {'input': 'tg-send --help', 'exitCode': 0}, {'input': 'which tg-send', 'exitCode': 0}):
            self.assertFalse(common.told_by_command(item), item)


class DeliveryBaseTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'delivery.sqlite'
        db = sqlite3.connect(self.path)
        db.execute('CREATE TABLE deliveries (run_id TEXT, payload TEXT, status TEXT)')
        db.execute('CREATE TABLE flow_outgoing (intent TEXT, source TEXT, state TEXT, result TEXT, updated TEXT)')
        db.executemany('INSERT INTO deliveries VALUES (?,?,?)', [
            ('sent', json.dumps({'deliveries': [{'method': 'sendRichMessage'}]}), 'sent'),
            ('fallback', '{}', 'fallback_sent'),                                            # запасная отправка без плана
            ('manual', json.dumps({'source': 'manual_telegram_delivery'}), 'sent'),
            ('ack', json.dumps({'deliveries': []}), 'sent'),
            ('thumb', json.dumps({'deliveries': [{'method': 'setMessageReaction'}]}), 'sent'),   # отметка, а не текст
            ('waiting', json.dumps({'deliveries': [{'method': 'sendMessage'}]}), 'pending')])
        own = json.dumps({'origin': 'manual_unattributed', 'sender_thread': None})
        alien = json.dumps({'origin': 'manual_unattributed', 'sender_thread': 'test-worker'})
        old_master = json.dumps({'origin': 'manual_unattributed', 'sender_thread': 'rotation:old'})
        service = json.dumps({'origin': 'service', 'sender_thread': None})        # сторож служб, не мастер
        to_owner, to_group = json.dumps({'chat': {'id': OWNER}, 'message_id': 71}), json.dumps({'chat': {'id': -5}})
        long_text = json.dumps([{'chat': {'id': OWNER}, 'message_id': 80}, {'chat': {'id': OWNER}, 'message_id': 81}])
        db.executemany('INSERT INTO flow_outgoing VALUES (?,?,?,?,?)', [
            ('a', own, 'sent', to_owner, '200.5'), ('b', own, 'sent', to_group, '201'), ('c', own, 'UNKNOWN', to_owner, '202'),
            ('d', json.dumps({'origin': 'unattributed', 'run': 'r'}), 'sent', to_owner, '203'),      # ответ моста, не tg-send
            ('e', own, 'sent', json.dumps([{'chat': {'id': OWNER}}]), '100'), ('f', own, 'sent', 'не json', '204'),
            ('g', alien, 'sent', to_owner, '300'),          # отправил другой тред (рутины, проверяющий): не слова мастера
            ('h', old_master, 'sent', to_owner, '301'),
            ('i', service, 'sent', to_owner, '302'),        # алерт сторожа совпал по времени: это не слова мастера
            ('j', own, 'sent', long_text, '303')])          # длинный текст ушёл двумя сообщениями
        db.commit()
        db.close()

    def test_fresh_inbox_without_optional_outgoing_table(self):
        owner = Path(self.tmp.name) / 'owner_id'
        owner.write_text(str(OWNER))
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE flow_outgoing")
        db.close()
        with patch.object(common, 'PRIVATE', Path(self.tmp.name)):
            self.assertEqual(common.tg_send_stamps(path=self.path), [])
            self.assertIn('sent', common.delivered_runs(path=self.path))

    def test_send_before_first_notification(self):
        with sqlite3.connect(self.path) as db:
            db.execute("DROP TABLE deliveries")
        db.close()
        self.assertEqual(common.delivered_runs(path=self.path), set())
        with self.assertRaises(sqlite3.OperationalError):
            common.delivery_rows("SELECT invalid_column FROM flow_outgoing", path=self.path, table="flow_outgoing")

    def test_delivered_runs_accepts_fallback_and_manual(self):
        self.assertEqual(common.delivered_runs(path=self.path), {'sent', 'fallback', 'manual'})
        self.assertEqual(common.delivered_runs(['manual', 'ack', 'nope'], self.path), {'manual'})
        self.assertEqual(common.delivered_runs([], self.path), set())
        self.assertEqual(common.delivered_runs(path=Path(self.tmp.name) / 'missing.sqlite'), set())

    def test_stamps_are_confirmed_tg_send_messages_to_the_owner(self):
        owner = Path(self.tmp.name) / 'owner_id'
        owner.write_text(f'{OWNER}\n')
        with patch.object(common, 'PRIVATE', Path(self.tmp.name)):
            self.assertEqual(common.tg_send_stamps(path=self.path), [100.0, 200.5, 301.0, 303.0])
            self.assertEqual(common.tg_send_stamps(150, self.path), [200.5, 301.0, 303.0])
            # Недельный отчёт сам называет треды, которые считает мастерскими (старый мастер вне архива ротаций).
            self.assertEqual(common.tg_send_stamps(150, self.path, extra=['test-worker']), [200.5, 300.0, 301.0, 303.0])
            self.assertEqual(common.tg_send_message_ids(150, self.path), {71, 80, 81})

    def test_tg_send_inside_a_shell_wrapper_is_still_a_send(self):
        when = {'startedAt': '2026-12-02T18:59:00Z', 'completedAt': '2026-12-02T18:59:02Z', 'exitCode': 0}
        stamps = [stamp('18:59:01')]          # 2026-12-02T18:59:01Z
        for command in ("bash -c 'tg-send ok'", 'bash -lc "cd /x && tg-send --file a.pdf"', "tg-send - <<'EOF'\nтекст\nEOF"):
            self.assertTrue(common.told_by_command({'input': command, **when}, stamps), command)
        for command in ('echo "tg-send example"', "grep -c 'tg-send' notes.md", 'tg-send --help',
                        "printf '%s' \"bash -c 'tg-send ok'\""):          # напечатанный пример вызова - не вызов
            self.assertFalse(common.told_by_command({'input': command, **when}, stamps), command)


class ResultRunsTests(unittest.TestCase):
    def test_report_and_notification_runs_both_belong_to_the_result(self):
        rows = [('r1', 'user_message', {'createdBy': 'agent', 'senderThreadId': 'child', 'text': 'отчёт'}),
                ('r2', 'notification', {'source': {'kind': 'delegated_task', 'childThreadId': 'child'}}),
                ('r2', 'notification', {'source': {'childThreadId': 'child'}}),
                ('r3', 'user_message', {'createdBy': 'user', 'senderThreadId': 'other', 'text': 'сообщение человека'}),
                ('r4', 'user_message', {'createdBy': 'agent', 'text': '[Служебное: письмо]'})]
        self.assertEqual(common.result_runs(rows), {'child': ['r1', 'r2']})

    def test_fate(self):
        finals = {'r1': '[[ack]]', 'r2': '[[ack]]', 'r3': 'Готово'}
        self.assertEqual(common.result_fate([], set(), set(), finals), 'none')
        self.assertEqual(common.result_fate(['r1', 'r2'], {'r1'}, set(), finals), 'sent')    # написал в первом ходе, второй закрыл [[ack]]
        self.assertEqual(common.result_fate(['r1', 'r3'], set(), {'r3'}, finals), 'sent')
        self.assertEqual(common.result_fate(['r1', 'r2'], set(), set(), finals), 'silent')
        self.assertEqual(common.result_fate(['r1', 'r3'], set(), set(), finals), 'text')


if __name__ == '__main__':
    unittest.main()
