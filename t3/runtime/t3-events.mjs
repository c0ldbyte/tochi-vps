#!/usr/bin/env node
// Read-only T3 shell subscription. stdout is final-answer NDJSON only.
import { readFile } from 'node:fs/promises';
import { acknowledgeFrame, frames, openSocket, requestFrame, succeeded, WebSocket } from './t3-socket.mjs';
import { pathToFileURL } from 'node:url';

export function redactSecrets(text) {
  return text
    .replace(/\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|\d{7,}:[A-Za-z0-9_-]{25,})\b/g, '[REDACTED]')
    .replace(/(\b(?:[\w-]*(?:token|password|passwd|secret|api[_-]?key|cookie)[\w-]*)["']?\s*[:=]\s*)(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;\r\n]+)/gi, '$1[REDACTED]')
    .replace(/(\bAuthorization\s*:\s*(?:Bearer|Basic)\s+)\S+/gi, '$1[REDACTED]');
}

export function finalAnswers(projection, sinceMs, source, includeChildren = false) {
  const thread = projection.thread;
  if (!thread || !thread.lineage || (!includeChildren && thread.lineage.parentThreadId !== null) || thread.lineage.sideChat === true) return [];
  const messages = new Map((projection.messages ?? []).map(message => [message.id, message]));
  const items = new Map();
  const userItems = new Map();
  const turnItems = [...(projection.turnItems ?? []), ...(projection.visibleTurnItems ?? []).map(row => row.item)];
  const notifications = new Map();
  const interactiveRuns = new Set();
  for (const item of turnItems) {
    if (item?.type === 'user_message') interactiveRuns.add(item.runId);
    if (item?.type === 'notification') notifications.set(item.id, item);
    if (item?.type === 'assistant_message') items.set(item.id, item);
    if (item?.type === 'user_message') userItems.set(item.messageId, item);
  }
  // Bounded projections expose the server wake as a notification, without the hidden input message.
  const tasks = new Map((projection.subagents ?? []).filter(task => task.origin === 'app_owned')
    .map(task => [task.id, task.runId]));
  const completionParents = new Map();
  for (const item of notifications.values()) {
    if (interactiveRuns.has(item.runId)) continue;
    const parents = item.source?.kind === 'delegated_task'
      ? item.source.taskIds.map(id => tasks.get(id)) : [];
    const parent = parents[0];
    const resolved = parent && parents.every(id => id === parent) ? parent : null;
    const prior = completionParents.get(item.runId);
    completionParents.set(item.runId, prior === undefined || prior === resolved ? resolved : null);
  }
  const output = [];
  for (const run of projection.runs ?? []) {
    if (run.status !== 'completed' || !run.completedAt || Date.parse(run.completedAt) < sinceMs) continue;
    // Intermediate assistant commentary uses the same type. Only the last assistant item
    // in a completed run qualifies, and a still-streaming last item blocks earlier ones.
    const latest = [...items.values()].filter(item => item.runId === run.id)
      .sort((a, b) => b.ordinal - a.ordinal)[0];
    if (!latest || latest.streaming !== false) continue;
    const message = messages.get(latest.messageId);
    if (message?.streaming === true) continue;
    const text = latest.textOmitted ? message?.text : latest.text;
    if (typeof text !== 'string' || !text.trim()) continue;
    const input = messages.get(run.userMessageId) ?? userItems.get(run.userMessageId);
    let origin;
    if (input?.text?.startsWith('[Telegram · ')) origin = 'telegram';
    else if (input?.createdBy === 'user') origin = 'user';
    else if (input?.createdBy === 'system' || input?.createdBy === 'agent') origin = 'system';
    let completionOriginRunId;
    if (origin !== 'telegram' && thread.lineage.parentThreadId === null) {
      const visited = new Set([run.id]);
      let current = run.id;
      while (completionParents.get(current)) {
        current = completionParents.get(current);
        if (visited.has(current)) {
          completionOriginRunId = undefined;
          break;
        }
        visited.add(current);
        completionOriginRunId = current;
      }
    }
    output.push({
      ...(completionOriginRunId ? { completionOriginRunId, input: 'system' } : {}),
      threadId: thread.id, title: redactSecrets(thread.title), runId: run.id,
      status: run.status, completedAt: run.completedAt, text: redactSecrets(text),
      parentThreadId: thread.lineage.parentThreadId, source, ...(origin && !completionOriginRunId ? { input: origin } : {}),
    });
  }
  return output.sort((a, b) => Date.parse(a.completedAt) - Date.parse(b.completedAt));
}

export function pendingQuestions(projection, sinceMs = 0) {
  const thread = projection.thread;
  if (!thread?.lineage || thread.lineage.parentThreadId !== null) return [];
  const items = [...(projection.turnItems ?? []), ...(projection.visibleTurnItems ?? []).map(row => row.item)];
  const output = [];
  for (const request of projection.runtimeRequests ?? []) {
    if (request.status !== 'pending' || Date.parse(request.createdAt) < sinceMs) continue;
    const item = items.find(item => item.requestId === request.id);
    if (!item?.runId) continue;
    const run = (projection.runs ?? []).find(run => run.id === item.runId);
    const input = (projection.messages ?? []).find(msg => msg.id === run?.userMessageId);
    if (!input?.text?.startsWith('[Telegram · ')) continue;
    const question = item.type === 'user_input_request'
      ? (item.questions ?? []).map(q => [q.question, ...(q.options ?? []).map(o => `${o.label}: ${o.description}`)].join('\n')).join('\n\n')
      : item.prompt || item.reason || 'T3 ожидает разрешение';
    const answeredLater = (projection.messages ?? []).some(msg =>
      msg.role === 'user' && msg.text?.startsWith('[Telegram · ') &&
      Date.parse(msg.createdAt) > Date.parse(request.createdAt));
    const instruction = 'Ответ здесь будет передан обычным сообщением. Это не закрывает native request: ' +
      'у read-only notifier нет orchestration:operate для runtime-request.respond. ' +
      'Автоподтверждения нет; native ответ требует штатного действия в T3.';
    output.push({threadId: thread.id, title: 'Запрос T3', runId: `request:${request.id}`,
      originRunId: item.runId, requestId: request.id, status: 'waiting', parentThreadId: null,
      text: redactSecrets(answeredLater ? `В T3 остался прежний незакрытый запрос, после него уже пришёл ответ в Telegram. Повторять ответ не нужно.\n\n${instruction}` : `${question}\n\n${instruction}`), input: 'telegram'});
  }
  return output;
}

export function updateProjection(projection, item) {
  if (item.kind === 'snapshot') {
    const p = item.projection;
    const items = new Map((p.turnItems ?? []).map(row => [row.id, row]));
    for (const row of p.visibleTurnItems ?? []) items.set(row.item.id, row.item);
    return { ...p, turnItems: [...items.values()], visibleTurnItems: [] };
  }
  const event = item.event;
  if (!projection || item.kind !== 'event') return projection;
  const fields = { 'message.updated': 'messages', 'turn-item.updated': 'turnItems',
    'run.created': 'runs', 'run.updated': 'runs', 'runtime-request.updated': 'runtimeRequests',
    'subagent.updated': 'subagents' };
  if (event.type === 'thread.updated') return { ...projection, thread: event.payload };
  const field = fields[event.type];
  if (!field) return projection;
  const records = new Map((projection[field] ?? []).map(row => [row.id, row]));
  records.set(event.payload.id, event.payload);
  return { ...projection, [field]: [...records.values()] };
}

export function liveAnswers(projection, sinceMs, source) {
  if (!projection?.thread?.lineage || projection.thread.lineage.parentThreadId !== null ||
      projection.thread.lineage.sideChat === true) return [];
  const output = [];
  const messages = new Map((projection.messages ?? []).map(row => [row.id, row]));
  const items = [...(projection.turnItems ?? []), ...(projection.visibleTurnItems ?? []).map(row => row.item)].filter(Boolean);
  for (const run of projection.runs ?? []) {
    const input = messages.get(run.userMessageId) ?? items.find(row => row.messageId === run.userMessageId);
    if (!input?.text?.startsWith('[Telegram · ')) continue;
    const base = { threadId: projection.thread.id, title: redactSecrets(projection.thread.title),
      parentThreadId: null, input: 'telegram', source };
    if (['failed', 'interrupted', 'cancelled'].includes(run.status) &&
        Date.parse(run.completedAt) >= sinceMs) {
      const text = run.status === 'failed'
        ? 'Не удалось завершить этот запрос: запуск агента завершился с ошибкой. Повторно автоматически не отправляю.'
        : 'Обработка этого запроса остановлена. Повторно автоматически не отправляю.';
      output.push({ ...base, runId: run.id, status: run.status, completedAt: run.completedAt, text });
    }
    if (run.status !== 'running') continue;
    const first = items.filter(row => row.type === 'assistant_message' && row.runId === run.id)
      .filter(row => Date.parse(messages.get(row.messageId)?.updatedAt ?? row.updatedAt ?? run.startedAt) >= sinceMs)
      .sort((a, b) => a.ordinal - b.ordinal)[0];
    const message = messages.get(first?.messageId);
    if (!first || first.streaming !== false || message?.streaming === true) continue;
    const text = first.textOmitted ? message?.text : first.text;
    if (!text?.trim() || text.includes('[[')) continue;
    output.push({ ...base, runId: `progress:${run.id}`, originRunId: run.id,
      status: 'running', createdAt: message?.updatedAt ?? first.updatedAt ?? run.startedAt, text: redactSecrets(text) });
  }
  return output;
}

function optionsFromArgs(args) {
  const options = { sinceMs: Date.now(), once: false, probe: false, threadId: null, requests: false,
    liveThread: null, liveSinceMs: Date.now(), flowSinceMs: null, flowThreadsFile: null };
  for (let i = 0; i < args.length; i++) {
    if (args[i] === '--requests') options.requests = options.once = true;
    else if (args[i] === '--once') options.once = true;
    else if (args[i] === '--probe') options.probe = options.once = true;
    else if (args[i] === '--since') options.sinceMs = Date.parse(args[++i]);
    else if (args[i] === '--thread-id') options.threadId = args[++i];
    else if (args[i] === '--flow-threads-file') options.flowThreadsFile = args[++i];
    else if (args[i] === '--flow-since') options.flowSinceMs = Date.parse(args[++i]);
    else if (args[i] === '--live-thread') options.liveThread = args[++i];
    else if (args[i] === '--live-since') options.liveSinceMs = Date.parse(args[++i]);
    else throw new Error('invalid_arguments');
  }
  if (!Number.isFinite(options.sinceMs) || !Number.isFinite(options.liveSinceMs) ||
      options.threadId === undefined || options.liveThread === undefined) throw new Error('invalid_arguments');
  return options;
}

function safeLog(code, fields = {}) {
  process.stderr.write(`${JSON.stringify({ component: 't3-events', code, ...fields })}\n`);
}

export async function connect(options, emitted, signal, Transport = WebSocket, token, renewAfter = 59 * 60_000) {
  const ws = await openSocket(Transport, token);
  return new Promise((resolve, reject) => {
    const pending = new Map();
    const signatures = new Map();
    let requestId = 1;
    let done = false;
    let synchronized = false;
    let queue = Promise.resolve();
    let projectionReads = 0;
    let answers = 0;
    let threadCount = 0;
    let liveProjection;
    let liveSynchronized = false;
    let liveSnapshots = 0;
    let liveEvents = 0;
    const initialTimer = setTimeout(() => finish(new Error('initial_sync_timeout')), 120000);
    // The server closes a read-only session at one hour. Reconnect deliberately,
    // retaining the emitted set and reconciling the new snapshot before that deadline.
    const renewal = options.once ? undefined : setTimeout(() => finish(), renewAfter);
    const onAbort = () => finish();
    signal.addEventListener('abort', onAbort, { once: true });

    function finish(error) {
      if (done) return;
      done = true;
      clearTimeout(initialTimer);
      clearTimeout(renewal);
      signal.removeEventListener('abort', onAbort);
      for (const request of pending.values()) {
        clearTimeout(request.timer);
        request.reject(new Error('connection_closed'));
      }
      pending.clear();
      ws.close();
      if (error) reject(error); else resolve();
    }
    function send(value) {
      if (ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify(value));
    }
    function call(tag, payload) {
      const id = String(++requestId);
      return new Promise((resolveCall, rejectCall) => {
        const timer = setTimeout(() => {
          pending.delete(id);
          rejectCall(new Error('projection_timeout'));
        }, 30000);
        pending.set(id, { resolve: resolveCall, reject: rejectCall, timer });
        send(requestFrame(id, tag, payload));
      });
    }
    async function reconcile(thread, source) {
      if (done || !thread?.lineage || (thread.lineage.parentThreadId !== null && options.flowSinceMs === null) || thread.lineage.sideChat === true) return;
      if (thread.lineage.parentThreadId !== null && Date.parse(thread.updatedAt) < options.flowSinceMs) return;
      if (thread.lineage.parentThreadId !== null) {
        let registered = [];
        try { registered = JSON.parse(await readFile(options.flowThreadsFile, 'utf8')); } catch { return; }
        if (!registered.includes(thread.id)) return;
      }
      if (options.threadId && options.threadId !== thread.id) return;
      if (options.liveThread === thread.id) return;
      if (Date.parse(thread.updatedAt) < options.sinceMs) return;
      // No polling: meaningful shell changes trigger bounded reads. Also read new
      // active runs: coalescing can hide a completed run behind the next run. Ignore
      // streaming text updates, but allow a terminal final body to arrive later.
      const signature = JSON.stringify([thread.latestRunId, thread.status, thread.latestRunCompletedAt, thread.pendingRuntimeRequest,
        thread.latestVisibleMessage?.id, thread.status === 'completed' ? thread.latestVisibleMessage?.updatedAt : null]);
      if (signatures.get(thread.id) === signature) return;
      const projection = await call('orchestration.getThreadProjection', { threadId: thread.id });
      projectionReads++;
      const questions = pendingQuestions(projection, options.sinceMs);
      if (options.requests) {
        process.stdout.write(`${JSON.stringify({requests: questions})}\n`);
        return;
      }
      const finals = [...finalAnswers(projection, thread.lineage.parentThreadId !== null ? options.flowSinceMs : options.sinceMs, source, options.flowSinceMs !== null), ...questions];
      if (thread.lineage.parentThreadId === null) {
        // Runs that outlive master rotation no longer have a live-thread subscription.
        finals.push(...liveAnswers(projection, options.liveSinceMs, source).filter(answer => answer.status !== 'running'));
      }
      if (thread.lineage.parentThreadId !== null && options.flowSinceMs !== null) {
        for (const run of projection.runs ?? []) {
          if (['failed', 'cancelled', 'interrupted'].includes(run.status) && Date.parse(run.completedAt) >= options.flowSinceMs)
            finals.push({threadId: thread.id, runId: run.id, parentThreadId: thread.lineage.parentThreadId,
              status: run.status, text:'Адресный запрос остановлен или завершился с ошибкой. Мастер получил событие; повторной отправки нет.',
              input:(projection.messages ?? []).find(m => m.id === run.userMessageId)?.text?.startsWith('[Telegram · ') ? 'telegram' : 'system',
              completedAt:run.completedAt});
        }
      }
      for (const answer of finals) {
        const key = `${answer.threadId}:${answer.runId}:${answer.completionOriginRunId ?? ''}`;
        if (emitted.has(key)) continue;
        if (done) return;
        process.stdout.write(`${JSON.stringify({ ...answer, emittedAt: new Date().toISOString() })}\n`);
        emitted.add(key);
        answers++;
      }
      signatures.set(thread.id, signature);
    }
    function handleLive(item) {
      if (done) return;
      if (item.kind === 'synchronized') {
        liveSynchronized = true;
        if (synchronized) clearTimeout(initialTimer);
        if (synchronized && options.once) finish();
        return;
      }
      liveProjection = updateProjection(liveProjection, item);
      if (item.kind === 'snapshot') liveSnapshots++;
      if (item.kind === 'event') liveEvents++;
      if (!liveProjection) return;
      if (item.kind === 'event') {
        const { type, payload } = item.event;
        if (!['run.created', 'run.updated', 'thread.updated', 'message.updated', 'turn-item.updated', 'runtime-request.updated', 'subagent.updated'].includes(type)) return;
        if ((type === 'message.updated' || type === 'turn-item.updated') && payload.streaming === true) return;
        if (type === 'turn-item.updated' && !['assistant_message', 'user_message', 'notification'].includes(payload.type)) return;
      }
      const source = liveSynchronized ? 'event' : 'snapshot';
      const answers = [...finalAnswers(liveProjection, options.sinceMs, source),
        ...liveAnswers(liveProjection, options.liveSinceMs, source),
        ...pendingQuestions(liveProjection, options.sinceMs)];
      for (const answer of answers) {
        const key = `${answer.threadId}:${answer.runId}:${answer.completionOriginRunId ?? ''}`;
        if (emitted.has(key)) continue;
        process.stdout.write(`${JSON.stringify({ ...answer, emittedAt: new Date().toISOString() })}\n`);
        emitted.add(key);
      }
    }
    async function handleItem(item) {
      if (done) return;
      if (item.kind === 'snapshot') {
        const threads = [...item.snapshot.threads, ...item.snapshot.archivedThreads];
        threadCount += threads.length;
        for (const thread of threads) await reconcile(thread, 'snapshot');
      } else if (item.kind === 'thread.updated') {
        await reconcile(item.thread, synchronized ? 'event' : 'snapshot');
      } else if (item.kind === 'synchronized') {
        synchronized = true;
        if (!options.liveThread || liveSynchronized) clearTimeout(initialTimer);
        if (options.probe) safeLog('probe_complete', { threadCount, projectionReads, answers, liveSnapshots, liveEvents });
        if (options.once && (!options.liveThread || liveSynchronized)) finish();
      }
    }
    ws.on('open', () => {
      if (options.liveThread) send({ _tag: 'Request', id: 'live', tag: 'orchestration.subscribeThread',
        payload: { threadId: options.liveThread, requestCompletionMarker: true, acceptBoundedSnapshot: true }, headers: [] });
      send({
      _tag: 'Request', id: '1', tag: 'orchestration.subscribeShell',
      // A full snapshot on every reconnect also reconciles failed reads and gaps.
      payload: { requestCompletionMarker: true }, headers: [],
      });
    });
    ws.on('message', data => {
      if (done) return;
      let incoming;
      try { incoming = frames(data); }
      catch { finish(new Error('invalid_rpc_json')); return; }
      for (const frame of incoming) {
        if (acknowledgeFrame(frame, send)) continue;
        if (frame._tag === 'Chunk') {
          if (String(frame.requestId) === 'live') {
            for (const item of frame.values ?? []) handleLive(item);
          }
          if (String(frame.requestId) === '1') {
            for (const item of frame.values ?? []) {
              queue = queue.then(() => handleItem(item));
              queue.catch(() => finish(new Error('reconciliation_failed')));
            }
          }
        } else if (frame._tag === 'Exit') {
          const id = String(frame.requestId);
          if (id === 'live') { finish(new Error('thread_stream_ended')); continue; }
          if (id === '1') { finish(new Error('shell_stream_ended')); continue; }
          const request = pending.get(id);
          if (!request) continue;
          pending.delete(id);
          clearTimeout(request.timer);
          if (succeeded(frame)) request.resolve(frame.exit.value);
          else request.reject(new Error('projection_rejected'));
        }
      }
    });
    ws.on('error', () => finish(new Error('websocket_failed')));
    ws.on('close', () => finish(done ? undefined : new Error('websocket_closed')));
    if (signal.aborted) finish();
  });
}

async function main() {
  const options = optionsFromArgs(process.argv.slice(2));
  const emitted = new Set();
  const controller = new AbortController();
  process.once('SIGINT', () => controller.abort());
  process.once('SIGTERM', () => controller.abort());
  let delay = 1000;
  while (!controller.signal.aborted) {
    const startedAt = Date.now();
    try {
      await connect(options, emitted, controller.signal);
      if (options.once || controller.signal.aborted) return;
    } catch (error) {
      safeLog(error.message);
      if (options.once) { process.exitCode = 1; return; }
    }
    if (Date.now() - startedAt > 60000) delay = 1000;
    await new Promise(resolve => {
      const onAbort = () => { clearTimeout(timer); resolve(); };
      const timer = setTimeout(() => { controller.signal.removeEventListener('abort', onAbort); resolve(); }, delay);
      controller.signal.addEventListener('abort', onAbort, { once: true });
    });
    delay = Math.min(delay * 2, 30000);
  }
}

if (process.argv[1] && import.meta.url === pathToFileURL(process.argv[1]).href) {
  main().catch(() => { safeLog('startup_failed'); process.exitCode = 1; });
}
