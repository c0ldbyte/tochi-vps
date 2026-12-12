import json
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import handoff_digest as digest

THREAD = 'rotation:test'
RUN = 'run:thread:test:ordinal:'


class DigestTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'state.sqlite'
        db = sqlite3.connect(self.path)
        db.execute('CREATE TABLE orchestration_v2_projection_threads (thread_id TEXT, title TEXT, created_at TEXT)')
        db.execute('CREATE TABLE orchestration_v2_projection_turn_items '
                   '(thread_id TEXT, run_id TEXT, type TEXT, status TEXT, ordinal INTEGER, payload_json TEXT)')
        db.execute('INSERT INTO orchestration_v2_projection_threads VALUES (?,?,?)',
                   (THREAD, 'Точи · тест', '2024-12-02T07:00:00.000Z'))
        db.commit()
        db.close()
        self.ordinal = 0

        @contextmanager
        def projection():
            db = sqlite3.connect(self.path)
            db.row_factory = sqlite3.Row
            try:
                yield db
            finally:
                db.close()
        self.stamps = []   # квитанции tg-send
        self.retired = Path(self.tmp.name) / 'retired.json'
        self.active_ctx = Path(self.tmp.name) / 'active-context.md'
        self.active_ctx.write_text('# Активный контекст владельца\n- **Тестовый проект:** Проверка отчёта\n', encoding='utf-8')
        for target in (patch.object(digest, 'LOCAL_ZONE', timezone.utc),
                       patch.object(digest.linear_api, 'enabled', return_value=True),
                       patch.object(digest, 'projection', projection),
                       patch.object(digest, 'DELIVERY_DB', Path(self.tmp.name) / 'missing.sqlite'),
                       patch.object(digest, 'RETIRED', self.retired),
                       patch.object(digest, 'ACTIVE_CONTEXT', self.active_ctx),
                       patch.object(digest, 'tg_send_stamps', lambda *_a, **_k: self.stamps)):
            target.start()
            self.addCleanup(target.stop)

    def item(self, run, kind, status='completed', thread=THREAD, **payload):
        self.ordinal += 1
        db = sqlite3.connect(self.path)
        db.execute('INSERT INTO orchestration_v2_projection_turn_items VALUES (?,?,?,?,?,?)',
                   (thread, RUN + str(run), kind, status, self.ordinal, json.dumps({'id': f'i{self.ordinal}', **payload})))
        db.commit()
        db.close()

    def linear(self, *_args, **_kwargs):
        nodes = [{'identifier': 'DEMO-7', 'title': 'Задача в работе', 'updatedAt': '2024-12-02T10:00:00Z', 'state': {'name': 'In Progress'}},
                 {'identifier': 'DEMO-9', 'title': 'Ждёт владельца', 'updatedAt': '2024-12-02T09:00:00Z', 'state': {'name': 'Needs Owner'}}]
        return nodes

    def build(self, runner=None, now=datetime(2024, 12, 2, 17, 0, tzinfo=timezone.utc)):
        with patch.object(digest.linear_api, 'open_issues', side_effect=runner or self.linear):
            return digest.build(THREAD, now=now)

    def test_digest_lists_workers_dialog_and_linear(self):
        self.item(1, 'user_message', text='[Telegram · личка · 02.12 20:00]\n[файл: /x/1.oga] [распознанная речь владельца: Проверь почту]\n'
                                          '(Правила ответа в Telegram: раздел AGENTS.md)', startedAt='2024-12-02T15:00:00.000Z')
        self.item(1, 'subagent', title='Проверка почты', driver='codex', prompt='Задача DEMO-7. Проверь почту',
                  childThreadId='child-a', startedAt='2024-12-02T15:00:10.000Z', completedAt='2024-12-02T15:05:00.000Z')
        self.item(1, 'assistant_message', text='Запустил проверку почты.', completedAt='2024-12-02T15:00:20.000Z')
        self.item(2, 'notification', source={'kind': 'delegated_task', 'childThreadId': 'child-a'})
        self.item(2, 'assistant_message', text='[[ack]]', completedAt='2024-12-02T15:05:30.000Z')
        self.item(3, 'subagent', status='running', title='Долгая сборка', driver='codex', prompt='без номера',
                  childThreadId='child-b', startedAt='2024-12-02T16:00:00.000Z')
        self.item(4, 'subagent', title='Отчёт', driver='codex', childThreadId='child-c', completedAt='2024-12-02T16:10:00.000Z')
        self.item(5, 'notification', source={'kind': 'delegated_task', 'childThreadId': 'child-c'})
        self.item(5, 'command_execution', input="tg-send 'итог'", startedAt='2024-12-02T16:10:30Z', completedAt='2024-12-02T16:10:32Z')
        self.item(5, 'assistant_message', text='[[ack]]')
        self.assertIn('«Отчёт» (codex), без задачи Linear; completed, 02.12 16:10 UTC; итог принят молча', self.build())
        self.stamps = [digest.parse('2024-12-02T16:10:31Z').timestamp()]   # появилась квитанция отправки
        text = self.build()
        self.assertTrue(text.startswith(digest.AUTO_MARK + ' 02.12 17:00 UTC)'))
        self.assertIn('«Долгая сборка» (codex), без задачи Linear; запущен 02.12 16:00 UTC; тред `child-b`', text)
        self.assertIn('«Проверка почты» (codex), DEMO-7; completed, 02.12 15:05 UTC; итог принят молча, владельцу не отправлен', text)
        self.assertIn('«Отчёт» (codex), без задачи Linear; completed, 02.12 16:10 UTC; итог отправлен владельцу', text)
        self.assertIn('владелец: [голосом] Проверь почту]\n  Мастер: Запустил проверку почты.', text)
        self.assertNotIn('Правила ответа', text)
        self.assertLess(text.index('DEMO-9 [Needs Owner]'), text.index('DEMO-7 [In Progress]'))

    def test_report_turn_with_message_counts_even_if_notification_was_acked(self):
        self.item(1, 'subagent', title='Раскраска календаря', driver='codex', childThreadId='child-a', completedAt='2024-12-02T16:00:00.000Z')
        self.item(2, 'user_message', text='Готово, раскрасил', createdBy='agent', senderThreadId='child-a')
        self.item(2, 'command_execution', input='tg-send --photo plan.png', startedAt='2024-12-02T16:00:10Z', completedAt='2024-12-02T16:00:12Z')
        self.item(2, 'assistant_message', text='[[ack]]')
        self.item(3, 'notification', source={'kind': 'delegated_task', 'childThreadId': 'child-a'})
        self.item(3, 'assistant_message', text='[[ack]]')
        self.stamps = [digest.parse('2024-12-02T16:00:11Z').timestamp()]
        self.assertIn('«Раскраска календаря» (codex), без задачи Linear; completed, 02.12 16:00 UTC; итог отправлен владельцу', self.build())

    def test_projects_are_listed_for_delegation_and_missing_table_is_not_an_error(self):
        self.assertNotIn('Проекты T3', self.build())                      # в журнале нет таблицы проектов: раздела просто нет
        db = sqlite3.connect(self.path)
        db.execute('CREATE TABLE projection_projects (project_id TEXT, title TEXT, workspace_root TEXT, deleted_at TEXT, archived_at TEXT)')
        db.executemany('INSERT INTO projection_projects VALUES (?,?,?,?,?)',
                       [('p-1', 'Мастер', '/srv/demo', None, None), ('p-2', 'Удалённый', '/x', '2024-11-01', None),
                        ('p-3', 'Архивный', '/y', None, '2024-11-01')])
        db.commit(); db.close()
        text = self.build()
        self.assertIn('## Проекты T3 (для `target.projectId` в delegate_task)\n- Мастер: `p-1` (/srv/demo)', text)
        for absent in ('Удалённый', 'Архивный'):
            self.assertNotIn(absent, text)

    def test_unsettled_results_of_earlier_masters_are_inherited(self):
        old, older, now = 'rotation:old', 'rotation:ancient', datetime(2024, 12, 3, 12, 0, tzinfo=timezone.utc)
        early = 'rotation:early'    # ушёл три дня назад, а его исполнитель закончил час назад
        self.retired.write_text(json.dumps({old: '2024-12-03T06:00:00.000Z', older: '2024-11-20T06:00:00.000Z',
                                            early: '2024-11-30T06:00:00.000Z', THREAD: '2024-12-03T11:00:00Z'}))
        self.item(6, 'subagent', thread=early, title='Долгая выгрузка', driver='codex', childThreadId='c5', completedAt='2024-12-03T11:00:00.000Z')
        self.item(1, 'subagent', thread=old, title='Проверка выгрузки', driver='codex', childThreadId='c1', completedAt='2024-12-03T07:00:00.000Z')
        self.item(2, 'subagent', thread=old, title='Проверка сборки', driver='codex', childThreadId='c2', completedAt='2024-12-03T07:10:00.000Z')
        self.item(3, 'notification', thread=old, source={'childThreadId': 'c2'})
        self.item(3, 'assistant_message', thread=old, text='[[ack]]')
        self.item(4, 'subagent', thread=old, title='Устаревший итог', driver='codex', childThreadId='c3', completedAt='2024-11-30T10:00:00.000Z')
        self.item(5, 'subagent', thread=older, title='Давний итог', driver='codex', childThreadId='c4', completedAt='2024-12-03T08:00:00.000Z')
        text = self.build(now=now)
        self.assertIn('## Итоги прежних мастеров за 48 ч, о которых владелец мог не узнать (2)', text)
        self.assertIn('«Долгая выгрузка» (codex)', text)
        self.assertIn('«Проверка выгрузки» (codex), без задачи Linear; completed, 03.12 07:00 UTC; итог мастером ещё не принят', text)
        for absent in ('Проверка сборки', 'Устаревший итог', 'Давний итог'):   # принят молча; за пределами 48 ч; мастер ушёл давно
            self.assertNotIn(absent, text)
        self.retired.unlink()
        self.assertNotIn('Итоги прежних мастеров', self.build(now=now))

    def test_long_list_says_how_many_lines_were_cut(self):
        lines = [f'- итог {number}' for number in range(30)]
        self.assertEqual(digest.newest(lines, 25), ['- (ещё 5 более ранних не показаны: смотри журнал ходов прежнего мастера)', *lines[5:]])
        self.assertEqual(digest.newest(lines[:3], 25), lines[:3])

    def test_disabled_linear_skips_request(self):
        with patch.object(digest.linear_api, 'enabled', return_value=False), \
             patch.object(digest.linear_api, 'open_issues') as request:
            text = digest.build(THREAD)
        request.assert_not_called()
        self.assertNotIn('## Linear', text)
        self.assertIn('## Активный контекст', text)

    def test_linear_failure_keeps_the_rest(self):
        self.item(1, 'user_message', text='[Telegram · личка]\nПривет', startedAt='2024-12-02T15:00:00.000Z')

        def broken(*_args, **_kwargs):
            raise subprocess.TimeoutExpired('linear', 25)
        text = self.build(broken)
        self.assertIn('Раздел «linear» не собран: TimeoutExpired', text)
        self.assertIn('владелец: Привет', text)

    def test_dialog_keeps_newest_when_long(self):
        for number in range(60):
            self.item(number, 'user_message', text=f'[Telegram · личка]\nвопрос {number} ' + 'ы' * 300,
                      startedAt='2024-12-02T15:00:00.000Z')
        text = self.build()
        self.assertLessEqual(len(text), digest.LIMIT)
        self.assertLessEqual(len(text.encode('utf-8')), digest.LIMIT_BYTES)
        self.assertIn('вопрос 59 ', text)
        self.assertNotIn('вопрос 0 ', text)

    def test_active_context_is_first_section_and_dialog_is_newest_first(self):
        self.item(1, 'user_message', text='[Telegram · личка]\nстарый вопрос', startedAt='2024-12-02T14:00:00.000Z')
        self.item(2, 'user_message', text='[Telegram · личка]\nсвежий вопрос', startedAt='2024-12-02T16:00:00.000Z')
        text = self.build()
        self.assertIn('## Активный контекст владельца', text)
        self.assertIn('Тестовый проект', text)
        self.assertLess(text.index('## Активный контекст владельца'), text.index('## Исполнители, которые ещё работают'))
        self.assertLess(text.index('свежий вопрос'), text.index('старый вопрос'))

    def test_write_markdown_adds_probe_token_and_respects_6000_byte_limit(self):
        md = Path(self.tmp.name) / 'handoff.md'
        big = '# Сводка (тест)\n' + ('строка кириллицы для проверки лимита\n' * 300)
        digest.write_markdown(md, big, probe_token='a1b2c3d4')
        raw = md.read_text(encoding='utf-8')
        self.assertIn('[handoff:a1b2c3d4]', raw.splitlines()[0])
        self.assertLessEqual(len(raw.strip()), digest.LIMIT)
        self.assertLessEqual(len(raw.encode('utf-8')), digest.LIMIT_BYTES)
        self.assertEqual(md.stat().st_mode & 0o777, 0o600)

    def test_unknown_thread_raises(self):
        with self.assertRaises(RuntimeError):
            digest.build('rotation:none')


class CombineTests(unittest.TestCase):
    AUTO = digest.AUTO_MARK + ' 07.12 12:00 UTC)\nтело'
    NOW = datetime(2024, 12, 7, 12, 0, tzinfo=timezone.utc)

    def test_own_summary_is_appended_within_48h(self):
        stamp = '[rotation:a · 2024-12-07T08:00:00+03:00]'
        text = digest.combine(self.AUTO, f'{stamp}\nМоя сводка', now=self.NOW)
        self.assertTrue(text.endswith(f'## Сводка, написанная прежним мастером {stamp}\nМоя сводка'))

    def test_inherited_summary_within_48h_is_marked_old_and_survives(self):
        s1 = '[rotation:a · 2024-12-06T16:00:00+03:00]'
        s2 = '[rotation:b · 2024-12-07T02:00:00+03:00]'
        s3 = '[rotation:c · 2024-12-07T10:00:00+03:00]'
        s4 = '[rotation:d · 2024-12-07T11:00:00+03:00]'
        first = digest.combine(self.AUTO, f'{s2}\n{s1}\nСтарая сводка', now=self.NOW)
        self.assertTrue(first.endswith(f'## Унаследованная старая сводка (могла устареть) {s1}\nСтарая сводка'))
        self.assertEqual(digest.combine(self.AUTO, f'{s3}\n' + first, now=self.NOW), first)
        own = digest.combine(self.AUTO, f'{s1}\nМоя сводка', now=self.NOW)
        later = digest.combine(self.AUTO, f'{s4}\n' + own, now=self.NOW)
        self.assertTrue(later.endswith(f'## Унаследованная старая сводка (могла устареть) {s1}\nМоя сводка'))

    def test_manual_and_zombie_summaries_older_than_48h_are_dropped(self):
        old_stamp = '[mcp:launch:old · 2024-11-30T15:20:33+03:00]'
        self.assertEqual(digest.combine(self.AUTO, f'{old_stamp}\nЗавершено сегодня (30.11)', now=self.NOW), self.AUTO)
        zombie_wrapped = (
            f'[rotation:recent · 2024-12-07T01:45:04+03:00]\n{self.AUTO}\n\n'
            f'## Унаследованная старая сводка (могла устареть) {old_stamp}\nЗавершено сегодня (30.11)'
        )
        self.assertEqual(digest.combine(self.AUTO, zombie_wrapped, now=self.NOW), self.AUTO)
        borderline_expired = '[rotation:old · 2024-12-05T14:59:00+03:00]'   # > 48 ч назад от 07.12 12:00 UTC
        self.assertEqual(digest.combine(self.AUTO, f'{borderline_expired}\nХвост', now=self.NOW), self.AUTO)

    def test_summary_without_valid_timestamp_is_dropped(self):
        self.assertEqual(digest.combine(self.AUTO, '[rotation:a · T1]\nБез даты', now=self.NOW), self.AUTO)

    def test_nothing_to_carry(self):
        for previous in ('', None, '(Сохранённой сводки нет.)', '[rotation:c · 2024-12-07T10:00:00+03:00]\n' + self.AUTO):
            self.assertEqual(digest.combine(self.AUTO, previous, now=self.NOW), self.AUTO)


if __name__ == '__main__':
    unittest.main()
