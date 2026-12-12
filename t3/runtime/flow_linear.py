"""Канонические обязательства в описании Linear. Локальный lock не заменяет server CAS."""
import fcntl
import linear_api
import json
import re
from pathlib import Path

from flow_store import digest

MARKER = re.compile(r'```tochi-flow-v1\n(.*?)\n```|<!-- tochi-flow/v1\n(.*?)\n\\?-->', re.S)
PRIVATE = Path(__file__).resolve().parent / '.private/flow'


class Obligations:
    def __init__(self, api=None, private=PRIVATE):
        self.api, self.private = api or linear_api.client(), Path(private)
        if self.api:
            self.private.mkdir(mode=0o700, parents=True, exist_ok=True)

    def issue(self, task):
        return self.api.issue(task) if self.api else None

    @staticmethod
    def record(issue):
        if not issue:
            return None
        found = MARKER.search(issue.get('description') or '')
        if not found:
            return None
        raw = found[1] if found[1] is not None else re.sub(r'\\([\[\]])', r'\1', found[2])
        try:
            data = json.loads(raw)
        except ValueError:
            return None
        if (not isinstance(data, dict) or data.get('schema') != 'tochi-flow/v1'
                or data.get('task') != issue.get('identifier') or not isinstance(data.get('revision'), int)):
            return None
        return data

    def change(self, task, expected_revision, change):
        if not self.api:
            raise linear_api.LinearError('Linear не подключён.')
        self.api.writable()
        with (self.private / (digest(task) + '.lock')).open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            issue = self.issue(task)
            if issue['state']['type'] in ('completed', 'canceled'):
                raise ValueError('issue is closed')
            record = self.record(issue)
            if not record and MARKER.search(issue.get('description') or ''):
                raise ValueError('invalid existing obligation, refusing to overwrite')
            if (record or {}).get('revision', 0) != expected_revision:
                raise ValueError('stale obligation revision')
            new = change(record)
            new['revision'] = expected_revision + 1
            new['schema'] = 'tochi-flow/v1'
            if new.get('task') != issue['identifier']:
                raise ValueError('binding identifier mismatch')
            if record and new['goal'] != record['goal']:
                raise ValueError('original goal must remain unchanged')
            if not new.get('next_step') or not new.get('owner_thread') or not new.get('scope'):
                raise ValueError('obligation requires owner, scope and concrete next step')
            description = issue.get('description') or ''
            block = '```tochi-flow-v1\n' + json.dumps(new, ensure_ascii=False, sort_keys=True) + '\n```'
            description = MARKER.sub(lambda _: block, description) if MARKER.search(description) else description + '\n\n' + block
            if self.issue(task)['updatedAt'] != issue['updatedAt']:
                raise ValueError('Linear changed during update; reread before retry')
            self.api.update(issue['id'], {'description': description})
            after = self.issue(task)
            if after['description'] != description or self.record(after) != new:
                raise RuntimeError('Linear obligation readback mismatch')
            return new

    def open(self):
        return self.api.issues() if self.api else []
