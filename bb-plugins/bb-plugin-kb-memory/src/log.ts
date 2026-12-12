// Append-only agent notes in the HOWTO-WRITE format:
//   - YYYY-MM-DD [topic/agent] text. source
// One line per call into <kb>/<inboxDir>/<agent>.md, under a lock file,
// after a secret check and a duplicate check against decisions-log.md and the inbox.

import { createReadStream, existsSync } from "node:fs";
import { appendFile, mkdir, open, readdir, stat, unlink } from "node:fs/promises";
import { join } from "node:path";
import { createInterface } from "node:readline";

export const DECISIONS_LOG = "decisions-log.md";
const LOCK_WAIT_MS = 5_000;
const LOCK_STALE_MS = 30_000;
const MIN_CONTAINS_CHARS = 20;

const SECRET_PATTERNS: Array<[RegExp, string]> = [
  [/\bsk-[A-Za-z0-9_-]{8,}/, "API key (sk-…)"],
  [/\bgh[pousr]_[A-Za-z0-9]{16,}/, "GitHub token"],
  [/\bgithub_pat_[A-Za-z0-9_]{16,}/, "GitHub token"],
  [/\bglpat-[A-Za-z0-9_-]{16,}/, "GitLab token"],
  [/\blin_api_[A-Za-z0-9]{16,}/, "Linear API key"],
  [/\bxox[abprs]-[A-Za-z0-9-]{8,}/, "Slack token"],
  [/\bAKIA[0-9A-Z]{16}\b/, "AWS access key"],
  [/\b\d{6,12}:AA[A-Za-z0-9_-]{30,}/, "Telegram bot token"],
  [/-----BEGIN [A-Z ]*PRIVATE KEY-----/, "private key"],
  [/(?<!\d)\d{13,19}(?!\d)/, "13–19 digits in a row (card number?)"],
  [/\b\d{4}([ -])\d{4}\1\d{4}\1\d{1,7}\b/, "card number"],
  [/\b[0-9a-f]{48,}\b/i, "long hex string"],
  [/(?=[A-Za-z0-9+/_=-]*\d)(?=[A-Za-z0-9+/_=-]*[a-z])(?=[A-Za-z0-9+/_=-]*[A-Z])[A-Za-z0-9+/_=-]{40,}/, "long base64 string"],
  [/(password|passwd|pwd|пароль)\s*[:=]\s*\S/i, "password value"],
];

/** Why the text looks like a secret, or null. */
export function secretReason(text: string): string | null {
  for (const [pattern, reason] of SECRET_PATTERNS) if (pattern.test(text)) return reason;
  return null;
}

/** Lowercase, no leading list mark or date, no punctuation, single spaces. */
export function normalize(text: string): string {
  return text
    .toLowerCase()
    .replace(/^\s*-\s*/, "")
    .replace(/\b\d{4}-\d{2}-\d{2}\b/g, " ")
    .replace(/[^\p{L}\p{N}]+/gu, " ")
    .trim();
}

/** A line repeats the note when it equals it or contains its text. */
export function isDuplicate(line: string, entry: string, text: string): boolean {
  const l = normalize(line);
  if (!l) return false;
  if (l === normalize(entry)) return true;
  const t = normalize(text);
  return t.length >= MIN_CONTAINS_CHARS && l.includes(t);
}

const oneLine = (s: string) => s.replace(/\s+/g, " ").trim();

export function validAgent(agent: string): boolean {
  return /^[a-z0-9][a-z0-9_-]{0,40}$/i.test(agent);
}

export function today(timezone: string, now = new Date()): string {
  return new Intl.DateTimeFormat("en-CA", { timeZone: timezone, year: "numeric", month: "2-digit", day: "2-digit" }).format(now);
}

export function formatEntry(date: string, topic: string, agent: string, text: string, source: string): string {
  let body = oneLine(text);
  if (!/[.!?…]$/.test(body)) body += ".";
  const tag = oneLine(topic).replace(/[\[\]]/g, "");
  return `- ${date} [${tag}/${agent}] ${body} ${oneLine(source)}`.trimEnd();
}

async function containsDuplicate(file: string, entry: string, text: string): Promise<boolean> {
  if (!existsSync(file)) return false;
  const input = createReadStream(file, "utf8");
  try {
    for await (const line of createInterface({ input, crlfDelay: Infinity })) {
      if (isDuplicate(line, entry, text)) return true;
    }
  } finally {
    input.destroy();
  }
  return false;
}

/** Exclusive lock through an O_EXCL lock file; a lock older than LOCK_STALE_MS is taken over. */
export async function withLock<T>(lockPath: string, fn: () => Promise<T>): Promise<T> {
  const deadline = Date.now() + LOCK_WAIT_MS;
  for (;;) {
    try {
      const handle = await open(lockPath, "wx", 0o600);
      await handle.writeFile(String(process.pid));
      await handle.close();
      break;
    } catch (error: any) {
      if (error?.code !== "EEXIST") throw error;
      const age = await stat(lockPath).then((s) => Date.now() - s.mtimeMs, () => 0);
      if (age > LOCK_STALE_MS) await unlink(lockPath).catch(() => undefined);
      else if (Date.now() > deadline) throw new Error(`kb inbox is locked (${lockPath})`);
      else await new Promise((r) => setTimeout(r, 50));
    }
  }
  try {
    return await fn();
  } finally {
    await unlink(lockPath).catch(() => undefined);
  }
}

export type LogInput = { agent: string; topic: string; text: string; source: string };
export type LogResult =
  | { status: "written"; file: string; line: string }
  | { status: "duplicate"; file: string; line: string }
  | { status: "refused"; reason: string };

export async function logNote(kbRoot: string, inboxDir: string, input: LogInput, date: string): Promise<LogResult> {
  const agent = input.agent.trim();
  if (!validAgent(agent)) return { status: "refused", reason: "agent must be a slug: letters, digits, - or _" };
  if (!oneLine(input.text)) return { status: "refused", reason: "text is empty" };
  if (!oneLine(input.topic)) return { status: "refused", reason: "topic is empty" };
  if (!oneLine(input.source)) return { status: "refused", reason: "source is empty" };
  const secret = secretReason(`${input.topic} ${input.text} ${input.source}`);
  if (secret) return { status: "refused", reason: `looks like a secret: ${secret}. Write the path of the file that holds it instead.` };

  const line = formatEntry(date, input.topic, agent, input.text, input.source);
  const dir = join(kbRoot, inboxDir);
  await mkdir(dir, { recursive: true, mode: 0o700 });
  const file = join(dir, `${agent}.md`);
  return withLock(join(dir, ".kb-log.lock"), async () => {
    const inboxFiles = (await readdir(dir)).filter((n) => n.endsWith(".md")).map((n) => join(dir, n));
    for (const candidate of [join(kbRoot, DECISIONS_LOG), ...inboxFiles]) {
      if (await containsDuplicate(candidate, line, input.text)) return { status: "duplicate", file: candidate, line };
    }
    await appendFile(file, `${line}\n`, { encoding: "utf8", mode: 0o600 });
    return { status: "written", file, line };
  });
}
