import { execFile } from 'node:child_process';
import { homedir } from 'node:os';
import { join } from 'node:path';
import { promisify } from 'node:util';

export class WebSocket extends globalThis.WebSocket {
  on(event, handler) {
    this.addEventListener(event, event === 'message' ? message => handler(message.data) : handler);
  }
}

const ENDPOINT = 'ws://127.0.0.1:3774/ws?orchestrationProtocol=2&clientSurface=web';

// The default connection is a local read-only observer. The rotation RPC
// supplies its own scoped token over stdin when it needs write access.
export async function issueObserver(run = promisify(execFile)) {
  try {
    const { stdout } = await run(join(homedir(), '.local/bin/t3'),
      ['auth', 'session', 'issue', '--scope', 'orchestration:read', '--ttl', '1h',
       '--label', 'Tochi notify', '--token-only'],
      { timeout: 10000, maxBuffer: 16384 });
    const token = stdout.trim();
    if (token && !/\s/.test(token)) return token;
  } catch {
    // execFile errors include stdout and stderr. Neither belongs in the journal.
  }
  throw new Error('observer_auth_failed');
}

export async function openSocket(Transport = WebSocket, token) {
  const bearer = token ?? await issueObserver();
  if (typeof bearer !== 'string' || !bearer || /\s/.test(bearer)) throw new Error('invalid_bearer');
  try {
    return new Transport(ENDPOINT, {
      headers: { Origin: 'http://127.0.0.1:3774', Authorization: 'Bearer ' + bearer },
    });
  } catch {
    throw new Error('websocket_init_failed');
  }
}

export function frames(data) {
  const parsed = JSON.parse(data.toString());
  return Array.isArray(parsed) ? parsed : [parsed];
}

export function requestFrame(id, tag, payload) {
  return { _tag: 'Request', id, tag, payload, headers: [] };
}

export function acknowledgeFrame(frame, send) {
  if (frame._tag === 'Ping') {
    send({ _tag: 'Pong' });
    return true;
  }
  if (frame._tag === 'Chunk') send({ _tag: 'Ack', requestId: frame.requestId });
  return false;
}

export function succeeded(frame) {
  return frame.exit?._tag === 'Success';
}
