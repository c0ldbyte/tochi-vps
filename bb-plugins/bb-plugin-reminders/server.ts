// reminders: time reminders for Точи without an LLM.
// A background tick every 30 s sends due reminders to the owner through tg-send,
// once per (id, fire_at). CLI `bb remind`, agent tool `remind_add`.

import { execFile } from "node:child_process";
import { homedir } from "node:os";
import { join } from "node:path";
import type { BbPluginApi } from "@get-bb/plugin-sdk";
import { z } from "zod";
import { USAGE, parseArgs } from "./src/cli.ts";
import { fireDue } from "./src/fire.ts";
import { DEFAULT_TZ, formatAt, plan, type When } from "./src/schedule.ts";
import { MIGRATIONS, createStore, type ListedReminder } from "./src/store.ts";

const TICK_MS = 30_000;
const SEND_TIMEOUT_MS = 30_000;
const MAX_TEXT = 4000;

const errorText = (error: unknown) => (error instanceof Error ? error.message : String(error));

/** Sleep that wakes early on abort or on wake(). */
function createWaker() {
  let wakeUp: (() => void) | null = null;
  return {
    wake: () => wakeUp?.(),
    sleep: (ms: number, signal: AbortSignal) => new Promise<void>((resolve) => {
      const done = () => { clearTimeout(timer); signal.removeEventListener("abort", done); wakeUp = null; resolve(); };
      const timer = setTimeout(done, ms);
      signal.addEventListener("abort", done, { once: true });
      wakeUp = done;
    }),
  };
}

function describe(r: ListedReminder): string {
  const when = r.next_at === null ? "-" : formatAt(r.next_at, r.tz);
  const kind = r.kind === "cron" ? `cron "${r.spec}"` : r.spec;
  const error = r.last_error ? `\n    ошибка: ${r.last_error}` : "";
  return `#${r.id} [${r.status}] ${when} · ${kind} · отправлено ${r.sent}\n    ${r.text}${error}`;
}

export default async function plugin(bb: BbPluginApi) {
  const settings = bb.settings.define({
    tgSendPath: { type: "string", label: "tg-send path", default: join(homedir(), ".local", "bin", "tg-send") },
    timezone: { type: "string", label: "Default timezone", default: DEFAULT_TZ },
  });
  const config = await settings.get();
  const db = bb.storage.database();
  bb.storage.migrate(db, MIGRATIONS);
  const store = createStore(db);
  const waker = createWaker();

  /** tg-send with a stable --request-id per firing; text on stdin, --plain so retries carry identical payloads. */
  const send = (key: string, text: string) => new Promise<void>((resolve, reject) => {
    const child = execFile(config.tgSendPath, ["--plain", "--request-id", key, "-"], { timeout: SEND_TIMEOUT_MS },
      (error, _stdout, stderr) => (error ? reject(new Error(String(stderr).trim() || error.message)) : resolve()));
    child.stdin?.on("error", () => {});
    child.stdin?.end(text);
  });

  function add(text: string, when: When, source: string): string {
    const clean = text.trim();
    if (!clean) throw new Error("нужен текст напоминания");
    if (clean.length > MAX_TEXT) throw new Error(`текст длиннее ${MAX_TEXT} символов`);
    const planned = plan(when, Date.now(), config.timezone);
    const id = store.add(clean, planned, source, Date.now());
    waker.wake();
    const repeat = planned.kind === "cron" ? `, дальше по cron "${planned.spec}"` : "";
    return `Напоминание #${id}: ${formatAt(planned.nextAt, planned.tz)}${repeat}`;
  }

  bb.cli.register({
    name: "remind",
    summary: "Reminders to Telegram without an LLM: add, list, cancel",
    commands: [
      { name: "add", summary: "Add a reminder (--at, --in or --cron)", usage: 'bb remind add "<text>" --at <HH:MM|ISO> [--tz] | --in 2h | --cron "<expr>" [--tz]' },
      { name: "list", summary: "Active and failed reminders (--all: every one)", usage: "bb remind list [--all]" },
      { name: "cancel", summary: "Cancel an active reminder", usage: "bb remind cancel <id>" },
    ],
    async run(argv) {
      try {
        const command = parseArgs(argv);
        if (command.name === "add") return { exitCode: 0, stdout: add(command.text, command.when, "cli") };
        if (command.name === "cancel") {
          return store.cancel(command.id)
            ? { exitCode: 0, stdout: `#${command.id} отменено` }
            : { exitCode: 1, stderr: `#${command.id}: нет активного напоминания с таким id` };
        }
        const rows = store.list(command.all);
        return { exitCode: 0, stdout: rows.length ? rows.map(describe).join("\n") : "напоминаний нет" };
      } catch (error) {
        const text = errorText(error);
        return { exitCode: 1, stderr: text === USAGE ? USAGE : `${text}\n\n${USAGE}` };
      }
    },
  });

  bb.agents.registerTool({
    name: "remind_add",
    description:
      "Schedule a reminder that is sent to the owner in Telegram at the given time without running an agent. " +
      "Give exactly one of: at (HH:MM or ISO date-time), in (duration like 2m, 1h30m, 2d), cron (5 fields). " +
      `The default timezone is ${config.timezone}. Use a different timezone only if requested.`,
    parameters: z.object({
      text: z.string().min(1).max(MAX_TEXT).describe("Reminder text, sent as is"),
      at: z.string().optional().describe("HH:MM (today or tomorrow) or ISO date-time, in tz unless it has an offset"),
      in: z.string().optional().describe("Delay: 30m, 2h, 1h30m, 1d"),
      cron: z.string().optional().describe('Repeat: 5-field cron in tz, e.g. "0 9 * * 1-5"'),
      tz: z.string().optional().describe(`IANA timezone, default ${config.timezone}`),
    }),
    execute(params, ctx) {
      try {
        return add(params.text, params, `agent:${ctx.threadId}`);
      } catch (error) {
        return { content: [{ type: "text", text: errorText(error) }], isError: true };
      }
    },
  });
  bb.agents.configure(() => ({ tools: ["remind_add"], skills: [] }));

  bb.background.service("tick", {
    async start(signal) {
      while (!signal.aborted) {
        try {
          const result = await fireDue(store, send, Date.now, (text) => bb.log.warn(text));
          if (result.sent || result.failed) bb.log.info(`sent ${result.sent}, failed ${result.failed}`);
        } catch (error) {
          bb.log.warn(`tick failed: ${errorText(error)}`);
        }
        await waker.sleep(TICK_MS, signal);
      }
    },
  });
}
