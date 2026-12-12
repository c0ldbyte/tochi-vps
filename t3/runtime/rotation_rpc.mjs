// Bounded, single-request client for the local T3 orchestration API.
import { acknowledgeFrame, frames, openSocket, requestFrame, succeeded } from './t3-socket.mjs';

let input = '';
for await (const chunk of process.stdin) input += chunk;
const tag = process.argv[2];
const {payload, token} = JSON.parse(input);
const ws = await openSocket(undefined, token);

let finished = false;
let submitted = false;
function finish(value, error, code = 1) {
  if (finished) return;
  finished = true;
  clearTimeout(timer);
  if (error) {
    process.stderr.write(error + '\n');
    process.exitCode = code;
  } else {
    process.stdout.write(JSON.stringify(value) + '\n');
  }
  ws.close();
}

const unavailable = () => submitted ? finish(null, 'response unavailable') : finish(null, 'request not sent', 3);
const timer = setTimeout(unavailable, 8000);
const send = value => ws.send(JSON.stringify(value));
ws.on('open', () => {
  if (finished) return;
  submitted = true;
  send(requestFrame('1', tag, payload));
});
ws.on('error', unavailable);
ws.on('close', unavailable);
ws.on('message', data => {
  for (const frame of frames(data)) {
    if (acknowledgeFrame(frame, send)) continue;
    if (String(frame.requestId) !== '1') continue;
    if (frame._tag === 'Chunk' && tag === 'scheduledTasks.subscribe') {
      return finish(frame.values[0]);
    }
    if (frame._tag === 'Exit') {
      if (succeeded(frame)) return finish(frame.exit.value);
      return finish(null, 'request rejected');
    }
  }
});
