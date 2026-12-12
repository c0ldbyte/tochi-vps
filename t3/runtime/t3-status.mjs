#!/usr/bin/env node
// Read-only снимок T3 для кнопки «📊 Статус»: один запрос orchestration.subscribeShell, печать JSON, выход.
// Выводит треды, которые работают или ждут ответа, плюс треды из аргументов (мастер, рутины).
// Текстов сообщений не выводит, только заголовки и статусы.
import { openSocket, frames, acknowledgeFrame } from './t3-socket.mjs';

const wanted = new Set(process.argv.slice(2));
const ws = await openSocket().catch(() => {
  process.stderr.write('t3_status_connection_failed\n');
  process.exit(1);
});
let done = false;
const timer = setTimeout(() => { process.stderr.write('t3_status_timeout\n'); process.exit(1); }, 25000);

function compact(thread, projects) {
  return {
    id: thread.id, title: thread.title, status: thread.status, project: projects.get(thread.projectId) ?? '',
    child: Boolean(thread.lineage?.parentThreadId), waiting: Boolean(thread.pendingRuntimeRequest?.blocking),
    startedAt: thread.latestRunStartedAt, completedAt: thread.latestRunCompletedAt, updatedAt: thread.updatedAt,
  };
}

ws.on('open', () => ws.send(JSON.stringify({ _tag: 'Request', id: '1', tag: 'orchestration.subscribeShell',
  payload: { requestCompletionMarker: true }, headers: [] })));
ws.on('message', data => {
  if (done) return;
  for (const frame of frames(data)) {
    if (acknowledgeFrame(frame, message => ws.send(JSON.stringify(message)))) continue;
    if (frame._tag !== 'Chunk') continue;
    for (const item of frame.values ?? []) {
      if (item.kind !== 'snapshot') continue;
      const projects = new Map((item.snapshot.projects ?? []).map(p => [p.id, p.title]));
      const threads = item.snapshot.threads
        .filter(t => !t.archivedAt && (['running', 'preparing', 'starting', 'queued', 'waiting'].includes(t.status) || t.pendingRuntimeRequest?.blocking || wanted.has(t.id)))
        .map(t => compact(t, projects));
      done = true;
      clearTimeout(timer);
      process.stdout.write(`${JSON.stringify(threads)}\n`, () => {
        ws.close();
        process.exit(0);
      });
      return;
    }
  }
});
ws.on('error', () => { if (!done) { process.stderr.write('t3_status_websocket_failed\n'); process.exit(1); } });
