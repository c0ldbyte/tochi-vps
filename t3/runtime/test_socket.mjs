import test from 'node:test';
import { connect } from './t3-events.mjs';
import assert from 'node:assert/strict';
import { join } from 'node:path';
import { homedir } from 'node:os';
import { issueObserver, openSocket, acknowledgeFrame } from './t3-socket.mjs';

test('observer requests only a short-lived read scope and never logs command output', async () => {
  const token = await issueObserver(async (binary, args) => {
    assert.equal(binary, join(homedir(), '.local/bin/t3'));
    assert.deepEqual(args, ['auth', 'session', 'issue', '--scope', 'orchestration:read',
      '--ttl', '1h', '--label', 'Tochi notify', '--token-only']);
    return { stdout: 'synthetic\n' };
  });
  assert.equal(token, 'synthetic');
  await assert.rejects(issueObserver(async () => { throw Error('do_not_print'); }),
    error => error.message === 'observer_auth_failed');
  await assert.rejects(issueObserver(async () => ({ stdout: 'line\nline' })), /auth_failed/);
});

test('local T3 connection uses Authorization, never URL parameters or persistent cookies', async () => {
  class Transport {
    constructor(path, options) { this.path = path; this.headers = options.headers; }
  }
  const ws = await openSocket(Transport, 'synthetic');
  const url = new URL(ws.path);
  assert.equal(url.origin, 'ws://127.0.0.1:3774');
  assert.equal(url.pathname, '/ws');
  assert.equal(url.searchParams.get('orchestrationProtocol'), '2');
  assert.ok(!ws.path.includes('synthetic'));
  assert.deepEqual(ws.headers, { Origin: 'http://127.0.0.1:3774', Authorization: 'Bearer synthetic' });
  await assert.rejects(openSocket(Transport, 'bad\nvalue'), /invalid_bearer/);
});

test('heartbeat and data acknowledgements', () => {
  const sent = [];
  const send = frame => sent.push(frame);
  assert.ok(acknowledgeFrame({ _tag: 'Ping' }, send));
  assert.equal(acknowledgeFrame({ _tag: 'Chunk', requestId: 'x' }, send), false);
  assert.deepEqual(sent, [{ _tag: 'Pong' }, { _tag: 'Ack', requestId: 'x' }]);
});


test('a scheduled observer renewal closes cleanly and preserves deduplication', async () => {
  let closed = 0;
  class Transport {
    on() {}
    close() { closed++; }
  }
  const emitted = new Set(['previous']);
  await connect({}, emitted, new AbortController().signal, Transport, 'synthetic', 5);
  assert.equal(closed, 1);
  assert.deepEqual([...emitted], ['previous']);
});
