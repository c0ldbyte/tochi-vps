"""Immutable completion/v1 snapshots and rebuildable task lookup; no semantic index."""
import fcntl
import json
import os
import re
import tempfile
from pathlib import Path

from flow_store import digest, encoded

KB = Path.home() / 'kb/t3-notes/projects'
PENDING = Path(__file__).resolve().parent / '.private/flow/cards'
FIELDS = {'project', 'direction', 'task', 'run', 'thread', 'revision', 'outcome', 'assigned', 'done',
          'verified', 'result', 'problems', 'remaining', 'sources', 'evidence', 'supersedes'}


def atomic(path, raw):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent)
    try:
        with os.fdopen(fd, 'wb') as stream:
            stream.write(raw)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
        directory = os.open(path.parent, os.O_DIRECTORY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class Cards:
    def __init__(self, root=KB, pending=PENDING):
        self.root, self.pending = Path(root), Path(pending)
        self.pending.mkdir(mode=0o700, parents=True, exist_ok=True)

    def save(self, card, *, reviewed=False):
        if set(card) not in (FIELDS, FIELDS | {'knowledge'}) or not card['run'] or card['revision'] < 1:
            raise ValueError('invalid completion/v1 fields')
        for key in ('project', 'direction', 'task'):
            if not re.fullmatch((r'[A-Za-z0-9_:-]+' if key == 'project' else r'[A-Za-z0-9_-]+'), card[key]):
                raise ValueError('unsafe completion scope')
        if card['outcome'] not in ('done_local', 'done_live', 'partial', 'staged', 'blocked', 'failed', 'cancelled'):
            raise ValueError('invalid completion outcome')
        identity = digest([card['project'], card['task'], card['run'], card['revision']])
        raw = (encoded(card) + '\n').encode()
        with (self.pending / '.lock').open('a') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            pending = self.pending / (identity + '.json')
            if pending.exists() and pending.read_bytes() != raw:
                raise ValueError('immutable completion conflict')
            if not pending.exists():
                atomic(pending, raw)
            # Human/agent minimization is mandatory; pattern detection is only an extra guard.
            if not reviewed or re.search(r'(?i)(?:sk-[\w-]{16,}|[\w.+-]+@[\w.-]+\.[a-z]{2,}|(?:token|password|secret)\s*[:=])', raw.decode()):
                return {'state': 'review_pending', 'pending': str(pending), 'key': identity}
            base = self.root / card['project'] / card['direction']
            dest = base / card['task'] / 'runs' / digest(card['run']) / f"r{card['revision']:04d}.md"
            content = b'<!-- completion/v1 historical snapshot; live status: Linear -->\n```json\n' + raw + b'```\n'
            if dest.exists() and dest.read_bytes() != content:
                raise ValueError('immutable card conflict')
            if not dest.exists():
                atomic(dest, content)
            # Rebuild only this direction shard after interrupted card→manifest writes.
            shard = {}
            for file in base.glob('*/runs/*/r*.md'):
                saved = file.read_bytes()
                obj = json.loads(saved.split(b'```json\n', 1)[1].rsplit(b'```', 1)[0])
                key = digest([obj['project'], obj['task'], obj['run'], obj['revision']])
                shard[key] = {'task': obj['task'], 'run': obj['run'], 'revision': obj['revision'],
                              'path': str(file.relative_to(self.root)), 'sha256': __import__('hashlib').sha256(saved).hexdigest(),
                              'outcome': obj['outcome'], 'supersedes': obj['supersedes']}
            knowledge = []
            for fact in card.get('knowledge', []):
                if (set(fact) != {'id', 'revision', 'text', 'sources', 'supersedes'}
                        or not re.fullmatch(r'[A-Za-z0-9_-]+', fact['id']) or fact['revision'] < 1):
                    raise ValueError('invalid knowledge fact')
                path = base / 'knowledge' / fact['id'] / f"v{fact['revision']:04d}.md"
                content_fact = (encoded(fact) + '\n').encode()
                if path.exists() and path.read_bytes() != content_fact:
                    raise ValueError('immutable knowledge conflict')
                if not path.exists():
                    atomic(path, content_fact)
                assert path.read_bytes() == content_fact
                knowledge.append(str(path.relative_to(self.root)))
            manifest = self.root / 'lookup' / card['project'] / (card['direction'] + '.json')
            atomic(manifest, encoded(shard).encode())
            entry = json.loads(manifest.read_text())[identity]
            assert dest.read_bytes() == content
            receipt = {'state': 'local_visible', 'key': identity, **entry, 'indexed_verified': False, 'backup_verified': False, 'knowledge': knowledge}
            atomic(self.pending / (identity + '.receipt.json'), encoded(receipt).encode())
            return receipt

    def lookup(self, project, direction, task):
        for value in (project, direction, task):
            if not re.fullmatch(r'[A-Za-z0-9_:-]+', value):
                raise ValueError('unsafe lookup scope')
        manifest = self.root / 'lookup' / project / (direction + '.json')
        if not manifest.exists():
            return []
        entries = [x for x in json.loads(manifest.read_text()).values() if x['task'] == task]
        for entry in entries:
            path = self.root / entry['path']
            if __import__('hashlib').sha256(path.read_bytes()).hexdigest() != entry['sha256']:
                raise ValueError('card readback checksum mismatch')
        return sorted(entries, key=lambda x: (x['run'], x['revision']))
