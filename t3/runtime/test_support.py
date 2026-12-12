"""Shared offline boundary, imported before application modules by every unit test."""
import json
import socket
import sqlite3
from contextlib import closing
import subprocess
import tempfile
from pathlib import Path
from unittest.mock import patch

TEMP = tempfile.TemporaryDirectory(prefix='tg-chief-test-')
PRIVATE = Path(TEMP.name)
ROOT = Path(__file__).resolve().parent
CONFIG = {'master_thread': 'test-master', 'inbox_dir': str(PRIVATE / 'inbox'),
          'tts_button': True, 'transcribe_enabled': True, 'flow_enabled': False, 'seen_tracking': False, 'tts_timeout': 2700}
(PRIVATE / 'inbox').mkdir()


def forbidden(*args, **kwargs):
    raise AssertionError('External I/O forbidden in unit tests: mock this boundary')


# These guards also catch newly added, unmocked paths and background threads.
_GUARDS = [patch.object(socket.socket, 'connect', forbidden),
           patch.object(socket.socket, 'connect_ex', forbidden),
           patch.object(subprocess, 'Popen', forbidden)]
for guard in _GUARDS:
    guard.start()

_read_text = Path.read_text


def fixture_read(path, *args, **kwargs):
    fixtures = {ROOT / 'config.json': json.dumps(CONFIG),
                ROOT / '.private/token': '0:test-token', ROOT / '.private/owner_id': '1'}
    if path in fixtures:
        return fixtures[path]
    return _read_text(path, *args, **kwargs)


with patch.object(Path, 'read_text', fixture_read):
    import tglib

tglib.PRIVATE = PRIVATE
tglib.CHATS_FILE = PRIVATE / 'chats.json'
import actions
import delivery
import seen
actions.DB_PATH = PRIVATE / 'actions.sqlite'
seen.DB_PATH = PRIVATE / 'seen.sqlite'
delivery.Outbox.__init__.__defaults__ = (PRIVATE / 'delivery.sqlite',)
import flow_store
flow_store.FlowStore.__init__.__defaults__ = (PRIVATE / 'delivery.sqlite',)
import rotation_common
rotation_common.DELIVERY_DB = PRIVATE / 'delivery.sqlite'
rotation_common.T3_DB = PRIVATE / 'statev2.sqlite'
# A real, empty queue projection for delivery tests. Production T3 is never queried.
with closing(sqlite3.connect(rotation_common.T3_DB)) as db:
    db.executescript("""
        CREATE TABLE orchestration_v2_projection_runs (
            run_id TEXT, thread_id TEXT, ordinal INT, status TEXT, payload_json TEXT
        );
        CREATE TABLE orchestration_v2_projection_messages (
            message_id TEXT, thread_id TEXT, run_id TEXT, role TEXT, created_at TEXT, payload_json TEXT
        );
    """)
rotation_common.ROUTE_LOCK = PRIVATE / 'master-route.lock'
rotation_common.PRIVATE = PRIVATE
rotation_common.CONFIG = PRIVATE / 'config.json'
rotation_common.CONFIG.write_text(json.dumps(CONFIG))
import bridge
bridge.PENDING_FILE = PRIVATE / "pending.json"
bridge.OFFSET_FILE = PRIVATE / "offset"
bridge.QUARANTINE_FILE = PRIVATE / "quarantine-updates.jsonl"
bridge.ROUTINES_STATE = PRIVATE / "routines-state.json"
bridge.ROUTE_LOCK = PRIVATE / "master-route.lock"
bridge.appsync.app_db = lambda: PRIVATE / 'app.sqlite'
bridge.BOT.update(id=111, username='test_bot')
import notify
notify.NOTIFICATIONS = PRIVATE / 'notifications.json'
notify.NOTIFICATIONS.write_text('{}')
