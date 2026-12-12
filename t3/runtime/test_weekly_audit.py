import json
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import weekly_audit as audit

THREAD = 'rotation:test'
SINCE = '2026-12-01T00:00:00.000Z'


class StudyTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(audit.linear_api, 'settings', return_value=None))
        self.enterContext(patch.object(audit.linear_journal, 'read_json', return_value={}))
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = sqlite3.connect(Path(self.tmp.name) / 'state.sqlite')
        self.db.row_factory = sqlite3.Row
        self.addCleanup(self.db.close)
        self.db.execute('CREATE TABLE orchestration_v2_projection_runs '
                        '(run_id TEXT, thread_id TEXT, status TEXT, requested_at TEXT, completed_at TEXT)')
        self.db.execute('CREATE TABLE orchestration_v2_projection_turn_items '
                        '(thread_id TEXT, run_id TEXT, type TEXT, status TEXT, ordinal INTEGER, payload_json TEXT)')
        self.ordinal = 0

    def run_(self, run, start, end, status='completed'):
        self.db.execute('INSERT INTO orchestration_v2_projection_runs VALUES (?,?,?,?,?)',
                        (run, THREAD, status, f'2026-12-02T{start}.000Z', f'2026-12-02T{end}.000Z'))

    def item(self, run, kind, status='completed', **payload):
        self.ordinal += 1
        self.db.execute('INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?,?)',
                        (THREAD, run, kind, status, self.ordinal, json.dumps({'id': f'i{self.ordinal}', **payload})))

    def study(self, sent, stamps=None, interim=None):
        return audit.study(self.db, [THREAD], SINCE, sent if isinstance(sent, dict) else set(sent), stamps, interim)

    def test_owner_messages_slow_answers_and_thumbs(self):
        self.run_('fast', '10:00:00', '10:00:30')
        self.item('fast', 'user_message', text='[Telegram · личка] от владельца\nКак дела?')
        self.item('fast', 'assistant_message', text='Всё хорошо')
        self.run_('slow', '11:00:00', '11:05:00')
        self.item('slow', 'user_message', text='[Telegram · личка] от владельца\nСобери отчёт')
        self.item('slow', 'assistant_message', text='Готово')
        self.run_('thumb', '12:00:00', '12:00:10')
        self.item('thumb', 'user_message', text='[Приложение · клиент]\nкак дела')
        self.item('thumb', 'assistant_message', text='[[ack]]')
        self.run_('lost', '13:00:00', '13:00:20')
        self.item('lost', 'user_message', text='[Telegram · личка] от владельца\nГде письмо?')
        self.item('lost', 'assistant_message', text='Письмо в папке')
        facts = self.study(['fast', 'slow'])
        self.assertEqual(facts['owner'], 4)
        self.assertEqual([(span, text) for span, _moment, text in facts['slow']], [(300, 'Собери отчёт')])
        self.assertEqual([(kind, text) for _moment, kind, text in sorted(facts['unanswered'])],
                         [('только 👍', 'как дела'), ('текст не доставлен (completed)', 'Где письмо?')])
        master = facts['masters'][0]
        self.assertEqual((master['runs'], master['slow'], master['worst']), (4, 1, 300))

    def test_waiting_is_measured_to_delivery_and_app_answers_need_no_telegram_receipt(self):
        self.run_('late', '10:00:00', '10:00:30')            # ход короткий, а доставка в Telegram запоздала на 7 минут
        self.item('late', 'user_message', text='[Telegram · личка] от владельца\nКогда вылет?')
        self.item('late', 'assistant_message', text='В 06:00')
        self.run_('app', '11:00:00', '11:00:20')
        self.item('app', 'user_message', text='[Приложение · клиент]\nЧто в плане?')
        self.item('app', 'assistant_message', text='Три задачи')
        self.run_('group', '12:00:00', '12:00:20')
        self.item('group', 'user_message', text='[Telegram · группа «Двор»] от участника\nТочи, привет')
        self.item('group', 'assistant_message', text='Привет')
        asked = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc).timestamp()
        facts = self.study({'late': asked + 420})
        self.assertEqual((facts['owner'], facts['groups'], facts['service']), (2, 1, 0))
        self.assertEqual([(span, text) for span, _moment, text in facts['slow']], [(420, 'Когда вылет?')])
        self.assertEqual(facts['unanswered'], [])

    def test_result_told_in_the_report_turn_is_heard_and_fresh_ones_wait(self):
        self.run_('r1', '10:00:00', '10:00:30')
        self.item('r1', 'user_message', text='[Telegram · личка] от владельца\nРаскрась календарь и проверь почту')
        self.item('r1', 'assistant_message', text='Запустил')
        self.item('r1', 'subagent', title='Цвета событий', driver='codex', childThreadId='c1', prompt='сделай',
                  startedAt='2026-12-02T10:00:10.000Z', completedAt='2026-12-02T10:05:00.000Z')
        self.item('r1', 'subagent', title='Разбор входящих', driver='codex', childThreadId='c2', prompt='сделай',
                  startedAt='2026-12-02T10:00:10.000Z', completedAt='2026-12-02T10:06:00.000Z')
        self.run_('r2', '10:05:10', '10:05:30')
        self.item('r2', 'user_message', text='Готово', createdBy='agent', senderThreadId='c1')
        self.item('r2', 'command_execution', input='tg-send --photo plan.png', startedAt='2026-12-02T10:05:20Z', completedAt='2026-12-02T10:05:22Z')
        self.item('r2', 'assistant_message', text='[[ack]]')
        self.run_('r3', '10:05:40', '10:05:50')
        self.item('r3', 'notification', source={'childThreadId': 'c1'})
        self.item('r3', 'assistant_message', text='[[ack]]')
        stamp = datetime(2026, 12, 2, 10, 5, 21, tzinfo=timezone.utc).timestamp()
        facts = self.study(['r1'], [stamp])
        self.assertEqual(facts['double_wake'], 1)
        soon = audit.executors(facts, datetime(2026, 12, 2, 11, 0, tzinfo=timezone.utc))
        self.assertEqual((soon['pending'], soon['silent']), (1, []))                      # шести часов ещё не прошло
        later = audit.executors(facts, datetime(2026, 12, 3, 11, 0, tzinfo=timezone.utc))
        self.assertEqual((later['pending'], [title for _m, _s, title in later['silent']]), (0, ['Разбор входящих']))

    def test_tg_send_plus_delivered_text_is_reported_as_possible_double(self):
        self.run_('svc', '10:00:00', '10:00:30')
        self.item('svc', 'user_message', text='Отчёт исполнителя')
        self.item('svc', 'command_execution', input="tg-send - <<'EOF'\nитог\nEOF", exitCode=0)
        self.item('svc', 'assistant_message', text='Итог: всё собрано')
        self.run_('pdf', '11:00:00', '11:00:30')            # файл через tg-send и пояснение финалом: это не дубль
        self.item('pdf', 'user_message', text='Отчёт исполнителя')
        self.item('pdf', 'command_execution', input='tg-send --file guide.pdf "Гайд"', exitCode=0)
        self.item('pdf', 'assistant_message', text='Отправил выше обновлённый гайд')
        facts = self.study(['svc', 'pdf'])
        self.assertEqual([text for _moment, text in facts['twice']], ['Итог: всё собрано'])

    def test_first_visible_text_queue_wait_and_interim_answer(self):
        self.run_('busy', '10:00:00', '10:06:00')            # мастер занят служебным ходом шесть минут
        self.item('busy', 'user_message', text='Отчёт исполнителя')
        self.item('busy', 'assistant_message', text='[[ack]]')
        self.run_('wait', '10:01:00', '10:07:00')            # сообщение владельца пять минут стоит в очереди
        self.item('wait', 'user_message', text='[Telegram · личка] от владельца\nЧто с билетами?')
        self.item('wait', 'assistant_message', text='Билеты куплены')
        self.run_('note', '11:00:00', '11:04:00')            # текст ушёл промежуточным сообщением, финал - отметка
        self.item('note', 'user_message', text='[Telegram · личка] от владельца\nКак там отчёт?')
        self.item('note', 'assistant_message', text='Почти готов, осталась вёрстка')
        self.item('note', 'assistant_message', text='[[ack]]')
        at = lambda clock: datetime.fromisoformat(f'2026-12-02T{clock}+00:00').timestamp()
        facts = self.study({'wait': at('10:07:05'), 'note': at('11:04:02')}, interim={'note': at('11:00:40')})
        self.assertEqual(sorted(round(span) for span in facts['first']), [40, 365])
        self.assertEqual(facts['queued'], [300, 0])
        self.assertEqual((facts['interim_only'], facts['unanswered']), (1, []))

    def test_long_commands_and_busy_turns_show_the_delegation_threshold(self):
        self.run_('self', '10:00:00', '10:09:00')
        self.item('self', 'user_message', text='[Telegram · личка] от владельца\nПодготовь отчёт')
        self.item('self', 'command_execution', input='python3 prepare_pdf.py', startedAt='2026-12-02T10:00:10.000Z',
                  completedAt='2026-12-02T10:03:47.000Z')
        for number in range(7):
            self.item('self', 'command_execution', input=f'ls {number}', startedAt='2026-12-02T10:04:00.000Z',
                      completedAt='2026-12-02T10:04:01.000Z')
        self.item('self', 'assistant_message', text='Подготовил')
        self.run_('mail', '11:00:00', '11:02:00')            # служебный ход: в счёт владельца не идёт
        self.item('mail', 'user_message', text='[Служебное: письмо на user@example.org от author@example.org, категория B — нужен ли черновик?]')
        for number in range(8):
            self.item('mail', 'command_execution', input=f'cat {number}', startedAt='2026-12-02T11:00:00.000Z',
                      completedAt='2026-12-02T11:00:40.000Z' if number == 0 else '2026-12-02T11:00:01.000Z')
        self.item('mail', 'assistant_message', text='[[ack]]')
        facts = self.study(['self'])
        self.assertEqual(sorted((span, text, owner) for span, _moment, text, owner in facts['long_commands']),
                         [(40, 'cat 0', False), (217, 'python3 prepare_pdf.py', True)])
        self.assertEqual((facts['busy_turns'], facts['busy_owner']), (2, 1))
        with patch.object(audit, 'open_auto_issues', lambda: []), patch.object(audit, 'sh', lambda *_a, **_k: ''), \
             patch.object(audit, 'OUT', Path(self.tmp.name) / 'none'):
            text = audit.render(7, datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc), facts, audit.executors(facts), run_tests=False)
        self.assertIn('Команд мастера дольше 30 с: 2 (на сообщения владельца 1, в служебных ходах 1)', text)
        self.assertIn('больше 6 команд: 2 (на сообщения владельца 1, служебных 1)', text)

    def test_turn_left_open_after_the_answer_and_slow_turn_without_commands(self):
        self.run_('timer', '10:00:00', '10:05:30')           # ответил за 20 секунд и ещё пять минут ждал таймер
        self.item('timer', 'user_message', text='[Telegram · личка] от владельца\nГотово?')
        self.item('timer', 'assistant_message', text='Почти готово', completedAt='2026-12-02T10:00:20.000Z')
        self.item('timer', 'assistant_message', text='[[ack]]', completedAt='2026-12-02T10:05:30.000Z')
        self.run_('fast', '11:00:00', '11:00:40')            # обычный короткий ответ
        self.item('fast', 'user_message', text='[Telegram · личка] от владельца\nКоторый час?')
        self.item('fast', 'assistant_message', text='Пять', completedAt='2026-12-02T11:00:40.000Z')
        self.run_('think', '12:00:00', '12:04:00')           # один финал через четыре минуты: долго, но ход закрыт вовремя
        self.item('think', 'user_message', text='[Telegram · личка] от владельца\nСравни тарифы')
        self.item('think', 'assistant_message', text='Сравнил', completedAt='2026-12-02T12:04:00.000Z')
        facts = self.study(['timer', 'fast', 'think'])
        self.assertEqual(facts['after_answer'], [(310, '2026-12-02T10:00:00.000Z', 'Готово?')])
        self.assertEqual(facts['quiet_slow'], 2)             # timer и think: дольше двух минут без команд

    def test_service_turns_mail_and_lost_finals(self):
        self.run_('mail-a', '10:00:00', '10:00:20')
        self.item('mail-a', 'user_message', text='[Служебное: письмо на user@example.org от boss@example.org, категория A]\nтекст')
        self.item('mail-a', 'assistant_message', text='[[ack]]')
        self.run_('mail-b', '10:10:00', '10:10:20')
        self.item('mail-b', 'user_message', text='[Служебное: письмо на user@example.org от hr@example.com, категория B]\nтекст')
        self.item('mail-b', 'command_execution', input="tg-send - <<'EOF'\nПришло письмо\nEOF", exitCode=0)
        self.item('mail-b', 'assistant_message', text='[[ack]]')
        self.run_('worker', '10:20:00', '10:20:30')
        self.item('worker', 'user_message', text='Отчёт исполнителя: всё собрано')
        self.item('worker', 'assistant_message', text='Отчёт по сборке готов')
        self.run_('rotation', '10:30:00', '10:30:30')
        self.item('rotation', 'user_message', text='[Служебное: ротация треда Точи, не сообщение владельца]')
        self.item('rotation', 'assistant_message', text='Сводку прочитал')
        facts = self.study([])
        self.assertEqual((facts['service'], facts['service_acks'], facts['service_text']), (3, 1, 1))
        self.assertEqual(facts['mail'], {'A': 1, 'B': 1})
        self.assertEqual([domain for _moment, domain in facts['mail_silent']], ['example.org'])
        self.assertEqual([text for _moment, text in facts['service_lost']], ['Отчёт по сборке готов'])

    def test_executors_summary_and_silent_results(self):
        self.run_('r1', '10:00:00', '10:00:30')
        self.item('r1', 'user_message', text='[Telegram · личка] от владельца\nСделай две вещи')
        self.item('r1', 'assistant_message', text='Запустил')
        self.item('r1', 'subagent', title='Выгрузка календаря отпусков', driver='codex', prompt='DEMO-1 выгрузи',
                  startedAt='2026-12-02T10:00:10.000Z', completedAt='2026-12-02T10:10:00.000Z')
        self.item('r1', 'subagent', title='Проверка таблицы', driver='codex', prompt='проверь',
                  startedAt='2026-12-02T10:00:10.000Z', completedAt='2026-12-02T10:00:50.000Z')
        self.item('r1', 'subagent', status='interrupted', title='Сборка примера', driver='claudeAgent', prompt='собери',
                  startedAt='2026-12-02T10:00:10.000Z', completedAt='2026-12-02T10:03:00.000Z')
        self.item('r1', 'subagent', status='running', title='Долгая задача', driver='codex', startedAt='2026-12-02T10:00:10.000Z')
        self.run_('r2', '10:11:00', '10:11:30')
        self.item('r2', 'user_message', text='Итог исполнителя')
        self.item('r2', 'assistant_message', text='Готова выгрузка календаря отпусков на 2027 год')
        facts = self.study(['r1', 'r2'])
        summary = audit.executors(facts, datetime(2026, 12, 3, tzinfo=timezone.utc))
        self.assertEqual((summary['count'], summary['short'], summary['with_issue']), (4, 1, 1))
        self.assertEqual(summary['drivers'], {'claudeAgent': 1, 'codex': 3})
        self.assertEqual([title for _moment, _status, title in summary['bad']], ['Сборка примера'])
        self.assertEqual(sorted(title for _moment, _status, title in summary['silent']),
                         ['Проверка таблицы', 'Сборка примера'])

    def test_render_survives_empty_week(self):
        facts = self.study([])
        with patch.object(audit, 'open_auto_issues', lambda: []), patch.object(audit, 'sh', lambda *_a, **_k: ''), \
             patch.object(audit, 'OUT', Path(self.tmp.name) / 'none'):
            text = audit.render(7, datetime(2026, 12, 9, 6, 0, tzinfo=timezone.utc), facts, audit.executors(facts), run_tests=False)
        self.assertIn('Сообщений владельца в личке и приложении: 0 ', text)
        self.assertIn('Прошлая сводка для сравнения: нет, это первая', text)


class DeliveredTests(unittest.TestCase):
    def test_manual_delivery_counts_and_empty_plan_does_not(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / 'delivery.sqlite'
            db = sqlite3.connect(path)
            db.execute('CREATE TABLE deliveries (run_id TEXT, payload TEXT, status TEXT, updated TEXT)')
            db.executemany('INSERT INTO deliveries VALUES (?,?,?,?)', [
                ('sent', json.dumps({'deliveries': [{'method': 'sendRichMessage'}]}), 'sent', '1700.5'),
                ('manual', json.dumps({'source': 'manual_telegram_delivery'}), 'sent', None),
                ('ack', json.dumps({'deliveries': []}), 'sent', '1'),
                ('thumb', json.dumps({'deliveries': [{'method': 'setMessageReaction'}]}), 'sent', '4'),
                ('spare', '{}', 'fallback_sent', '1800'),
                ('waiting', json.dumps({'deliveries': [{'method': 'sendMessage'}]}), 'pending', '2'),
                ('progress:sent', json.dumps({'deliveries': [{'method': 'sendMessage'}]}), 'sent', '1650'),
                ('progress:sent', json.dumps({'deliveries': [{'method': 'sendRichMessageDraft'}]}), 'sent', '1600'),
                ('progress:sent', json.dumps({'deliveries': []}), 'sent', '1500'),     # мост ничего не показал
                ('progress:empty', json.dumps({'deliveries': []}), 'sent', '5'),
                ('progress:waiting', json.dumps({'deliveries': [{'method': 'sendMessage'}]}), 'pending', '3')])
            db.commit()
            db.close()
            self.assertEqual(audit.delivered_runs(path), {'sent': 1700.5, 'manual': 0.0, 'spare': 1800.0})
            self.assertEqual(audit.interim_times(path), {'sent': 1600.0})
        self.assertEqual(audit.delivered_runs(Path('/nonexistent/delivery.sqlite')), {})


if __name__ == '__main__':
    unittest.main()
