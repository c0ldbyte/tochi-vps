import linear_api
import unittest
from datetime import datetime, timezone

import linear_journal as journal

NOW = datetime(2026, 12, 2, 18, 0, tzinfo=timezone.utc)
SINCE = '2026-12-02T17:00:00.000Z'


def sub(key, run, status='completed', title='Сборка отчёта', prompt='Сделай отчёт', child='child', start='17:10:00', end='17:20:00', **extra):
    return ('master', run, 'subagent', status,
            {'id': key, 'title': title, 'prompt': prompt, 'driver': 'codex', 'childThreadId': child,
             'startedAt': f'2026-12-02T{start}.000Z', 'completedAt': f'2026-12-02T{end}.000Z' if status != 'running' else None,
             'result': 'Готово, отчёт лежит в папке.', **extra})


def note(run, child):
    return ('master', run, 'notification', 'completed', {'source': {'kind': 'delegated_task', 'childThreadId': child}})


def final(run, text):
    return ('master', run, 'assistant_message', 'completed', {'text': text})


class Refuses(journal.Preview):
    def issue(self, identifier):
        return None


class JournalTests(unittest.TestCase):
    def run_step(self, items, state=None, api=None, sent=(), stamps=None):
        self.state = state or {'since': SINCE}
        self.api = api or journal.Preview()
        journal.step(self.state, items, self.api, NOW, delivered=lambda runs: set(runs) & set(sent), stamps=stamps)
        return [call[0] for call in self.api.calls]

    def test_long_delegate_without_issue_gets_auto_issue_and_is_closed(self):
        items = [('master', 'r1', 'user_message', 'completed', {'text': '[Telegram · личка]\nСобери отчёт, пиши на a.b@example.org'}),
                 sub('s1', 'r1', prompt='Act as the implementation sub-agent for this task.\n\nСобери отчёт, телефон +0 (999) 000-00-00',
                     result='Готово, отчёт лежит в папке.\nСтатус: done_local'),
                 note('r2', 'child'), final('r2', 'Отчёт готов')]
        self.assertEqual(self.run_step(items, sent=['r2']), ['create', 'comment', 'done'])
        _, title, description = self.api.calls[0]
        self.assertEqual(title, 'Сборка отчёта')
        self.assertIn('Тред исполнителя: `child`', description)
        self.assertIn('✔ Исполнитель «Сборка отчёта» закончил: completed, 10 мин. Итог отправлен владельцу.', self.api.calls[1][2])
        self.assertIn('Полный итог в треде `child`.', self.api.calls[1][2])
        written = ' '.join(str(part) for call in self.api.calls for part in call)
        for private in ('Собери отчёт', 'example.org', '999', 'отчёт лежит в папке'):   # ни поручение, ни бриф, ни итог в Linear не идут
            self.assertNotIn(private, written)
        self.assertEqual(self.run_step(items, self.state, sent=['r2']), [])   # повторный проход ничего не пишет

    def test_explicit_issue_gets_comments_and_keeps_its_state(self):
        items = [sub('s1', 'r1', prompt='Задача DEMO-77. Сделай', start='17:10:00', end='17:10:40'), note('r2', 'child'), final('r2', '[[ack]]')]
        self.assertEqual(self.run_step(items), ['comment', 'comment'])
        self.assertEqual(self.api.calls[0][1], 'id-DEMO-77')
        self.assertIn('Мастер принял итог без сообщения владельцу.', self.api.calls[1][2])

    def test_work_project_or_foreign_issue_is_never_touched(self):
        self.assertEqual(self.run_step([sub('s1', 'r1', prompt='DEMO-5 Закрытый проект')], api=Refuses()), [])
        self.assertTrue(self.state['tasks']['s1']['closed'])

    def test_short_lookup_is_skipped_and_running_one_waits(self):
        items = [sub('quick', 'r1', start='17:10:00', end='17:10:50', child='c1'),
                 sub('fresh', 'r2', status='running', start='17:59:00', child='c2')]
        self.assertEqual(self.run_step(items), [])
        self.assertEqual(self.state['tasks']['quick']['skipped'], 'короткая справка')
        self.assertNotIn('closed', self.state['tasks']['fresh'])

    def test_running_delegate_opens_issue_then_follow_up_joins_it(self):
        first = sub('s1', 'r1', status='running', start='17:30:00', child='c1')
        self.assertEqual(self.run_step([first]), ['create'])
        done = sub('s1', 'r1', start='17:30:00', end='17:40:00', child='c1')
        follow = sub('s2', 'r2', status='running', start='17:41:00', child='c2', title='Доработка')
        calls = self.run_step([done, note('r2', 'c1'), follow, final('r2', '[[ack]]')], self.state)
        self.assertEqual(calls, ['comment', 'comment'])     # итог первого и запуск второго в той же задаче, без закрытия
        self.assertEqual({call[1] for call in self.api.calls}, {'new-1'})
        self.assertEqual(self.state['tasks']['s2']['issue'], 'DEMO-1')

    def test_result_waits_for_master_turn_and_failure_keeps_issue_open(self):
        waiting = [sub('s1', 'r1', start='17:40:00', end='17:58:00')]
        self.assertEqual(self.run_step(waiting), ['create'])            # итог есть, мастер его ещё не принял: ждём
        failed = [sub('s1', 'r1', status='failed', start='17:40:00', end='17:45:00')]
        self.assertEqual(self.run_step(failed), ['create', 'comment'])  # прошло больше 10 минут: пишем как есть, не закрываем
        self.assertIn('✖', self.api.calls[1][2])
        self.assertIn('Мастер этот итог не принял.', self.api.calls[1][2])

    def test_old_delegates_and_daily_cap(self):
        self.assertEqual(self.run_step([sub('old', 'r1', start='16:00:00', end='16:30:00')]), [])
        many = [sub(f's{n}', f'r{n}', child=f'c{n}') for n in range(10)]
        calls = self.run_step(many)
        self.assertEqual(calls.count('create'), journal.MAX_NEW_PER_RUN)
        state = {'since': SINCE, 'day': NOW.astimezone(journal.handoff_digest.LOCAL_ZONE).date().isoformat(), 'created_today': journal.MAX_NEW_PER_DAY}
        self.assertEqual(self.run_step(many, state), [])

    def test_linear_failure_on_one_record_does_not_block_others(self):
        class Flaky(journal.Preview):
            def issue(self, identifier):
                if identifier == 'DEMO-1':
                    raise RuntimeError('linear call failed')
                return super().issue(identifier)
        items = [sub('bad', 'r1', prompt='DEMO-1', child='c1'), note('r3', 'c1'), final('r3', '[[ack]]'),
                 sub('good', 'r2', prompt='DEMO-2', child='c2'), note('r4', 'c2'), final('r4', '[[ack]]')]
        api = Flaky()
        self.assertEqual(self.run_step(items, api=api), ['comment', 'comment'])
        self.assertEqual({call[1] for call in api.calls}, {'id-DEMO-2'})
        self.assertNotIn('closed', self.state['tasks']['bad'])           # временный сбой: запись ждёт повтора
        later = NOW + journal.timedelta(seconds=journal.GIVE_UP_SECONDS + 60)
        journal.step(self.state, items, api, later, delivered=lambda runs: set())
        self.assertEqual(self.state['tasks']['bad']['skipped'], 'Linear не принимал запись сутки')

    def test_follow_up_reopens_closed_auto_issue(self):
        first = [sub('s1', 'r1', child='c1', result='Готово.\nСтатус: done_local'), note('r2', 'c1'), final('r2', '[[ack]]')]
        self.assertEqual(self.run_step(first), ['create', 'comment', 'done'])
        follow = sub('s2', 'r2', status='running', start='17:41:00', child='c2', title='Доработка')
        self.assertEqual(self.run_step(first + [follow], self.state), ['reopen', 'comment'])
        done = sub('s2', 'r2', start='17:41:00', end='17:45:00', child='c2', title='Доработка', result='Готово.\nСтатус: done_live')
        calls = self.run_step(first + [done, note('r3', 'c2'), final('r3', '[[ack]]')], self.state)
        self.assertEqual(calls, ['comment', 'done'])

    def test_forgotten_records_are_not_processed_again(self):
        items = [sub('s1', 'r1', child='c1', result='Готово.\nСтатус: done_local'), note('r2', 'c1'), final('r2', '[[ack]]')]
        self.assertEqual(self.run_step(items), ['create', 'comment', 'done'])
        later = NOW + journal.timedelta(days=journal.KEEP_DAYS + 1)
        for _ in range(2):
            api = journal.Preview()
            journal.step(self.state, items, api, later, delivered=lambda runs: set())
            self.assertEqual(api.calls, [])
        self.assertEqual(self.state['tasks'], {})

    def test_command_that_only_mentions_tg_send_is_not_a_delivery(self):
        base = [sub('s1', 'r1', prompt='DEMO-77', child='c1'), note('r2', 'c1'), final('r2', 'Готово, отчёт собран')]
        for command, exit_code, fate in (('which tg-send || ls ~/tg-chief/tg-send', 0, 'Мастер ответил текстом.'),
                                         ("~/tg-chief/tg-send - <<'EOF'\nитог\nEOF", 1, 'Мастер ответил текстом.'),
                                         ("~/tg-chief/tg-send - <<'EOF'\nитог\nEOF", 0, 'Итог отправлен владельцу.'),
                                         ('cd /x && tg-send --photo a.png', 0, 'Итог отправлен владельцу.')):
            run = ('master', 'r2', 'command_execution', 'completed', {'input': command, 'exitCode': exit_code})
            self.run_step(base + [run])
            self.assertIn(fate, self.api.calls[1][2], command)

    def test_unfinished_outcome_keeps_the_auto_issue_open(self):
        for outcome, closes in (('blocked', False), ('waiting_approval', False), ('staged', False), ('done_local', True)):
            items = [sub('s1', 'r1', child='c1', result=f'Сделал, что мог.\n\nСтатус: `{outcome}` - подробности выше'),
                     note('r2', 'c1'), final('r2', '[[ack]]')]
            calls = self.run_step(items)
            self.assertEqual(calls, ['create', 'comment', 'done'] if closes else ['create', 'comment'], outcome)
            self.assertIn(f'Статус в отчёте исполнителя: {outcome}.', self.api.calls[1][2])
            self.assertEqual('Задача остаётся в работе' in self.api.calls[1][2], not closes)
            self.assertEqual(self.run_step(items, self.state), [])                 # и на следующих проходах не закрывается
        self.run_step([sub('s1', 'r1', child='c1'), note('r2', 'c1'), final('r2', '[[ack]]')])
        self.assertIn('Статус в отчёте исполнитель не указал.', self.api.calls[1][2])
        self.assertNotIn('done', [c[0] for c in self.api.calls])

    def test_missing_quoted_or_midtext_outcome_does_not_close_auto_issue(self):
        cases = (
            '',
            'Готово без строки статуса.',
            '> Статус: done_live',
            'Статус: done_live\nНо осталась ещё одна строка ниже.',
            'В инструкции было: Статус: done_local',
        )
        for text in cases:
            items = [sub('s1', 'r1', child='c1', result=text), note('r2', 'c1'), final('r2', '[[ack]]')]
            calls = self.run_step(items)
            self.assertEqual(calls, ['create', 'comment'], text)
            self.assertIsNone(self.state['tasks']['s1']['outcome'], text)
            self.assertFalse(self.state['tasks']['s1'].get('issue_closed'), text)
            self.assertEqual(self.run_step(items, self.state), [])

    def test_follow_up_after_results_of_two_tasks_does_not_guess_the_parent(self):
        started = [sub('s1', 'r1', status='running', start='17:20:00', prompt='DEMO-5. Починить выгрузку', child='c1'),
                   sub('s2', 'r1', status='running', start='17:20:00', prompt='DEMO-6. Обновить словарь', child='c2')]
        self.assertEqual(self.run_step(started), ['comment', 'comment'])
        # Мастер одним ходом принял итоги по двум разным задачам и запустил ещё одного исполнителя без номера.
        follow = sub('s3', 'r2', status='running', start='17:41:00', child='c3', title='Доработка')
        self.run_step(started + [note('r2', 'c1'), note('r2', 'c2'), follow], self.state)
        self.assertEqual(self.state['tasks']['s3']['issue'], 'DEMO-1')        # своя запись, а не первая попавшаяся задача
        same = sub('s4', 'r3', status='running', start='17:42:00', child='c4', title='Ещё доработка')
        self.run_step(started + [note('r3', 'c1'), note('r3', 'c1'), same], self.state)
        self.assertEqual(self.state['tasks']['s4']['issue'], 'DEMO-5')        # оба итога по одной задаче: родитель однозначен

    def test_neighbours_in_one_turn_get_separate_records(self):
        items = [sub('s1', 'r1', status='running', start='17:30:00', prompt='DEMO-5. Починить выгрузку', child='c1', title='Выгрузка'),
                 sub('s2', 'r1', status='running', start='17:30:00', prompt='Найти гостиницу в центре города', child='c2', title='Гостиница')]
        self.assertEqual(self.run_step(items), ['comment', 'create'])
        self.assertEqual(self.state['tasks']['s1']['issue'], 'DEMO-5')
        self.assertEqual(self.state['tasks']['s2']['issue'], 'DEMO-1')

    def test_issue_number_deep_in_the_brief_is_an_example_not_the_task(self):
        brief = 'Собери сводку по продажам за неделю. ' + 'Подробности и контекст. ' * 20 + 'Оформи как в DEMO-77.'
        self.assertEqual(self.run_step([sub('s1', 'r1', status='running', start='17:30:00', prompt=brief)]), ['create'])
        self.assertEqual(self.run_step([sub('s2', 'r2', status='running', start='17:30:00', child='c2',
                                            prompt='Act as the implementation sub-agent for this task.\n\nDEMO-77. Сводка')]), ['comment'])

    def test_retry_after_lost_answer_reuses_the_issue_linear_already_made(self):
        class Lost(journal.Preview):
            made = False

            def create(self, title, description, label):
                if not self.made:
                    self.made = True
                    raise RuntimeError('ответ Linear оборвался')
                return super().create(title, description, label)

            def find(self, marker):
                self.calls.append(('find', marker))
                return ('found-id', 'DEMO-900') if self.made else None
        api, items = Lost(), [sub('s1', 'r1', status='running', start='17:30:00', child='c1')]
        self.assertEqual(self.run_step(items, api=api), [])
        self.assertEqual(self.run_step(items, self.state, api), ['find'])       # задачу нашли, вторую не создаём
        self.assertEqual((self.state['tasks']['s1']['issue'], self.state['tasks']['s1']['issue_id']), ('DEMO-900', 'found-id'))
        self.assertNotIn('error_since', self.state['tasks']['s1'])

    def test_master_told_owner_in_the_report_turn_and_acked_the_notification(self):
        report = ('master', 'r2', 'user_message', 'completed', {'createdBy': 'agent', 'senderThreadId': 'c1', 'text': 'Готово'})
        send = ('master', 'r2', 'command_execution', 'completed',
                {'input': "tg-send - <<'EOF'\nитог\nEOF", 'startedAt': '2026-12-02T17:21:00Z', 'completedAt': '2026-12-02T17:21:02Z'})
        items = [sub('s1', 'r1', prompt='DEMO-77', child='c1'), report, send, final('r2', '[[ack]]'), note('r3', 'c1'), final('r3', '[[ack]]')]
        stamp = journal.handoff_digest.parse('2026-12-02T17:21:01Z').timestamp()
        self.run_step(items, stamps=[stamp])
        self.assertIn('Итог отправлен владельцу.', self.api.calls[1][2])
        self.run_step(items, stamps=[])                                        # квитанции нет: команда сообщением не считается
        self.assertIn('Мастер принял итог без сообщения владельцу.', self.api.calls[1][2])
        fresh = [sub('s1', 'r1', prompt='DEMO-77', child='c1', start='17:40:00', end='17:58:00'), *items[1:4]]
        self.assertEqual(self.run_step(fresh, stamps=[stamp]), ['comment'])    # уведомления ещё нет: ждём второго хода

    def test_masks(self):
        key = 'lin_' + 'api_' + 'demo' * 6
        bot = '1' * 9 + ':' + 'demo' * 9
        text = journal.clean(f'Ключ {key} и бот {bot}, дата 02.12 22:02, DEMO-1', 200)
        self.assertEqual(text, 'Ключ <ключ> и бот <ключ>, дата 02.12 22:02, DEMO-1')
        secret = journal.clean('password=Qwerty!123 PASSWORD: "abc def" token = tok_1 github_' + 'pat_' + 'demo' * 6 + ' '
                               'Authorization: Bearer abc.def-ghi_jklmnop curl -H "Bearer zzzzzzzzzzzzzzzz" '
                               'https://user:hunter2@host/x пароль: секрет123', 400)
        for leak in ('Qwerty', 'abc', 'def', 'tok_1', 'demo', 'jklmnop', 'zzzz', 'hunter2', 'секрет123'):
            self.assertNotIn(leak, secret)
        self.assertIn('https://user:<ключ>@host/x', secret)
        self.assertEqual(journal.clean('PR #1 выкачен, токены не менялись: всё ок', 100), 'PR #1 выкачен, токены не менялись: всё ок')

    def test_closed_issue_is_treated_as_unnumbered_and_creates_auto_issue(self):
        api = journal.Preview(closed={'DEMO-500'})
        items = [sub('s1', 'r1', prompt='DEMO-500. Новое поручение на закрытую карточку', child='c1',
                     result='Готово.\nСтатус: done_local'),
                 note('r2', 'c1'), final('r2', '[[ack]]')]
        calls = self.run_step(items, api=api)
        self.assertEqual(calls, ['create', 'comment', 'done'])
        self.assertEqual(self.state['tasks']['s1']['issue'], 'DEMO-1')


    def test_another_team_is_not_copied_to_personal_journal(self):
        self.assertEqual(self.run_step([sub('s1', 'r1', prompt='OTHER-1. Пример задачи')]), [])
        self.assertTrue(self.state['tasks']['s1']['closed'])

    def test_issue_state_classification_and_cache(self):
        seen = []

        def request(document, variables):
            team = {'key': 'DEMO', 'id': 'chosen'}
            if 'organization' in document:
                return {'viewer': {'organization': {'urlKey': 'example'}}, 'teams': {'nodes': [team]}}
            key = variables['id']
            seen.append(key)
            state = {'DEMO-1': 'completed', 'DEMO-2': 'canceled', 'DEMO-3': 'started'}[key]
            return {'issue': {'id': 'id-' + key, 'team': team, 'state': {'type': state}}}

        api = journal.Linear(linear_api.Client({'team': 'DEMO', 'workspace': 'example', 'mode': 'manage'}, request))
        for _ in range(2):
            self.assertEqual(api.issue('DEMO-1'), journal.CLOSED_ISSUE)
            self.assertEqual(api.issue('DEMO-2'), journal.CLOSED_ISSUE)
            self.assertEqual(api.issue('DEMO-3'), 'id-DEMO-3')
        self.assertEqual(seen, ['DEMO-1', 'DEMO-2', 'DEMO-3'])


if __name__ == '__main__':
    unittest.main()
