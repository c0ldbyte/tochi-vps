"""Offline tests for the Linear client and the optional integration."""
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import flow_linear
import flow_status
import linear_api
import linear_journal


class LinearTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.config = self.root / 'linear.json'
        self.key = self.root / 'linear_key'
        self.state = self.root / 'journal.json'
        self.enterContext(patch.object(linear_api, 'CONFIG', self.config))
        self.enterContext(patch.object(linear_api, 'KEY', self.key))
        self.enterContext(patch.object(linear_journal, 'STATE', self.state))
        self.connection = self.enterContext(patch.object(linear_api.http.client, 'HTTPSConnection'))
        self.transport = self.enterContext(patch.object(linear_api, 'transport', self.request))
        self.calls = []
        self.team = {'id': 'team', 'key': 'EXAMPLE', 'states': {'nodes': [
            {'id': 'doing', 'name': 'В работе', 'type': 'started'},
            {'id': 'done', 'name': 'Готово', 'type': 'completed'}]}}
        self.issue = {'id': 'issue', 'identifier': 'EXAMPLE-1', 'team': {'key': 'EXAMPLE', 'id': 'team'},
                      'state': {'name': 'In Review', 'type': 'started'}, 'url': 'https://example.org/task',
                      'updatedAt': 'first', 'title': 'Проверка', 'description': 'Исходный текст'}
        self.workspace = 'example'
        self.pages = None

    def configure(self, mode='read'):
        self.config.write_text(json.dumps(dict(team='example', workspace='example', mode=mode)))
        self.key.write_text('test-only')
        self.key.chmod(0o600)

    def request(self, query, variables):
        self.calls.append((query, variables))
        if 'organization' in query:
            return {'viewer': {'organization': {'urlKey': self.workspace}}, 'teams': {'nodes': [self.team]}}
        if 'issues(' in query:
            if self.pages is not None:
                return {'issues': self.pages.pop(0)}
            return {'issues': {'nodes': [self.issue], 'pageInfo': {'hasNextPage': False}}}
        if 'issue(' in query:
            return {'issue': self.issue.copy()}
        if 'issueCreate(' in query:
            return {'issueCreate': {'success': True, 'issue': self.issue}}
        if 'issueUpdate(' in query:
            self.issue.update(variables['input'])
            return {'issueUpdate': {'success': True}}
        if 'commentCreate(' in query:
            return {'commentCreate': {'success': True}}
        raise AssertionError(query)

    def cli(self, *args, ok=True):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = linear_api.main(args)
        self.assertNotIn('test-only', out.getvalue() + err.getvalue())
        self.assertEqual(code, 0 if ok else 1, err.getvalue())
        return json.loads(out.getvalue()) if ok else err.getvalue()

    def journal(self):
        with patch('sys.argv', ['linear_journal.py']):
            return linear_journal.main()

    def test_off_requires_no_credentials_or_t3(self):
        self.assertEqual(self.cli('--check'), {'enabled': False})
        self.assertEqual(self.cli('--open'), [])
        self.assertEqual(self.cli('--needs-owner'), [])
        self.assertEqual(linear_api.open_issues(), [])
        self.assertEqual(flow_status.status_lines(), [])
        self.assertEqual(flow_linear.Obligations().open(), [])
        self.assertIsNone(flow_linear.Obligations().issue('EXAMPLE-1'))
        self.assertEqual(self.journal(), 0)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.calls, [])
        self.connection.assert_not_called()

    def test_read_disallows_all_writes_before_transport(self):
        self.configure()
        for args in [('--create', 'Задача'), ('--comment', 'EXAMPLE-1', 'Шаг'), ('--move', 'EXAMPLE-1', 'Готово')]:
            self.assertIn('read', self.cli(*args, ok=False))
        with self.assertRaises(linear_api.LinearError):
            flow_linear.Obligations(private=self.root).change('EXAMPLE-1', 0, lambda _: {})
        self.assertEqual(self.journal(), 0)
        self.assertFalse(self.state.exists())
        self.assertEqual(self.calls, [])

    def test_downgrade_and_explicit_disable_block_in_progress_writes(self):
        self.configure('manage')
        api = linear_api.client()
        self.configure('read')
        with self.assertRaises(linear_api.LinearError):
            api.comment('issue', 'Нельзя отправлять')
        self.configure('off')
        self.assertFalse(linear_api.enabled())
        self.assertEqual(self.cli('--check'), {'enabled': False})
        self.assertEqual(self.calls, [])

    def test_check_workspace_team_and_read(self):
        self.configure()
        self.assertEqual(self.cli('--check'), {'enabled': True, 'mode': 'read', 'team': 'EXAMPLE', 'workspace': 'example'})
        self.assertEqual(self.cli('--states'), ['В работе', 'Готово'])
        self.assertEqual(self.cli('--show', 'example-1')['title'], 'Проверка')
        self.assertEqual(self.cli('--needs-owner')[0]['identifier'], 'EXAMPLE-1')
        self.issue['state']['name'] = 'В работе'
        self.assertEqual(self.cli('--needs-owner'), [])
        self.assertEqual(len(self.cli('--open')), 1)
        self.assertTrue(all('mutation' not in call[0] for call in self.calls))

    def test_foreign_workspace_team_and_issue_blocked(self):
        self.configure('manage')
        self.workspace = 'different'
        self.cli('--create', 'Задача', ok=False)
        self.workspace = 'example'
        self.team['key'] = 'DIFFERENT'
        self.cli('--check', ok=False)
        self.team['key'] = 'EXAMPLE'
        self.issue['team']['id'] = 'other'
        self.cli('--open', ok=False)
        self.cli('--comment', 'EXAMPLE-1', 'Статус', ok=False)
        self.cli('--move', 'OTHER-1', 'Готово', ok=False)
        self.assertTrue(all('mutation' not in call[0] for call in self.calls))

    def test_per_team_pagination_and_since(self):
        self.configure()
        self.pages = [
            {'nodes': [self.issue], 'pageInfo': {'hasNextPage': True, 'endCursor': 'next-page'}},
            {'nodes': [], 'pageInfo': {'hasNextPage': False}}]
        since = '2025-01-01T00:00:00Z'
        self.assertEqual(linear_api.open_issues(since=since), [self.issue])
        for _, variables in self.calls[-2:]:
            self.assertEqual(variables['filter']['team'], {'id': {'eq': 'team'}})
            self.assertEqual(variables['filter']['updatedAt'], {'gte': since})
        self.assertEqual(self.calls[-1][1]['after'], 'next-page')

    def test_manage_scoped_mutations(self):
        self.configure('manage')
        self.cli('--create', 'Проверка', '--description', 'Тест', '--state', 'В работе')
        self.assertEqual(self.calls[-1][1]['input'], {
            'teamId': 'team', 'title': 'Проверка', 'description': 'Тест', 'stateId': 'doing'})
        self.cli('--move', 'EXAMPLE-1', 'Готово')
        self.assertEqual(self.calls[-1][1], {'id': 'issue', 'input': {'stateId': 'done'}})
        self.cli('--comment', 'EXAMPLE-1', 'Текст')
        self.assertEqual(self.calls[-1][1]['input'], {'issueId': 'issue', 'body': 'Текст'})
        self.cli('--move', 'EXAMPLE-1', 'Другой статус', ok=False)
        self.assertEqual(sum('mutation' in call[0] for call in self.calls), 3)

    def test_manage_preserves_description_and_detects_stale_bindings(self):
        self.configure('manage')
        api = flow_linear.Obligations(private=self.root)
        record = {'task': 'EXAMPLE-1', 'goal': 'Цель', 'next_step': 'Шаг', 'owner_thread': 'thread', 'scope': 'demo'}
        saved = api.change('EXAMPLE-1', 0, lambda _: record)
        self.assertEqual(saved['revision'], 1)
        self.assertTrue(self.issue['description'].startswith('Исходный текст'))
        self.assertEqual(api.record(self.issue), saved)
        with self.assertRaisesRegex(ValueError, 'stale'):
            api.change('EXAMPLE-1', 0, lambda old: old)
        with self.assertRaisesRegex(ValueError, 'original goal'):
            api.change('EXAMPLE-1', 1, lambda old: {**old, 'goal': 'другая цель'})
        self.assertEqual(sum('mutation' in call[0] for call in self.calls), 1)

    def test_first_manage_run_does_not_copy_prior_history(self):
        self.configure('manage')
        with patch.object(linear_journal, 'load_items') as load:
            self.assertEqual(self.journal(), 0)
            state = json.loads(self.state.read_text())
            self.assertEqual(state['scope'], ['example', 'EXAMPLE'])
            self.assertEqual(state['tasks'], {})
            self.assertEqual(self.state.stat().st_mode & 0o777, 0o600)
            self.state.write_text(json.dumps({**state, 'scope': ['other', 'OTHER'], 'tasks': {'old': {}}}))
            self.assertEqual(self.journal(), 0)
            self.assertEqual(json.loads(self.state.read_text())['tasks'], {})
            state['generation'] = -1
            self.state.write_text(json.dumps({**state, 'tasks': {'paused': {}}}))
            self.assertEqual(self.journal(), 0)
            self.assertEqual(json.loads(self.state.read_text())['tasks'], {})
            load.assert_not_called()
        self.assertEqual(self.calls, [])


if __name__ == '__main__':
    unittest.main()
