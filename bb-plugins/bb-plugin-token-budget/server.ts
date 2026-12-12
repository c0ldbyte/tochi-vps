// token-budget: daily token totals of the Agents plugin.
//
// Every 10 minutes the new lines of metrics.jsonl are added to totals per
// (day in the timezone, agent, kind). `bb budget today|week` prints them.
// When today's input + cacheWrite + output passes dailyLimit, one warning per
// day goes to the owner through tg-send. Failures are logged and never stop the plugin.

import { spawn } from "node:child_process";
import { homedir } from "node:os";
import { join } from "node:path";
import type { BbPluginApi } from "@get-bb/plugin-sdk";
import { dayOf, lastDays } from "./src/agg.ts";
import { checkAlert } from "./src/alert.ts";
import { report } from "./src/report.ts";
import { MIGRATIONS, createStore } from "./src/store.ts";

const TG_SEND_TIMEOUT_MS = 30_000;

const errorText = (error: unknown) => (error instanceof Error ? error.message : String(error));

/** Text goes through stdin (`tg-send -`), so a leading "-" is never read as a flag. */
function tgSend(path: string, text: string): Promise<void> {
  return new Promise((resolve, reject) => {
    const child = spawn(path, ["-"], { stdio: ["pipe", "ignore", "pipe"] });
    let stderr = "";
    const timer = setTimeout(() => child.kill("SIGKILL"), TG_SEND_TIMEOUT_MS);
    child.stderr.on("data", (chunk) => { stderr += chunk; });
    child.on("error", (error) => { clearTimeout(timer); reject(error); });
    child.on("close", (code, signal) => {
      clearTimeout(timer);
      if (code === 0) resolve();
      else reject(new Error(`tg-send exited ${code ?? signal}: ${stderr.trim().slice(-300)}`));
    });
    child.stdin.on("error", () => {});
    child.stdin.end(text);
  });
}

export default async function plugin(bb: BbPluginApi) {
  const settings = bb.settings.define({
    dailyLimit: { type: "number", label: "Daily limit, tokens (input + cacheWrite + output)", default: 3_000_000 },
    metricsPath: { type: "string", label: "Agents metrics file", default: join(homedir(), ".bb", "agents", "metrics.jsonl") },
    timezone: { type: "string", label: "Timezone for days", default: process.env.TZ || "UTC" },
    tgSendPath: { type: "string", label: "tg-send path", default: join(homedir(), ".local", "bin", "tg-send") },
  });
  const db = bb.storage.database();
  bb.storage.migrate(db, MIGRATIONS);
  const store = createStore(db);

  function ingest(metricsPath: string, timezone: string): string | null {
    try {
      const result = store.ingest(metricsPath, timezone);
      if (result.reset) bb.log.warn(`${metricsPath} shrank or was replaced: read again from the start`);
      return null;
    } catch (error) {
      const text = `ingest ${metricsPath}: ${errorText(error)}`;
      bb.log.warn(text);
      return text;
    }
  }

  async function tick() {
    const config = await settings.get();
    ingest(config.metricsPath, config.timezone);
    const day = dayOf(Date.now(), config.timezone);
    try {
      const result = await checkAlert(store, day, config.dailyLimit, (text) => tgSend(config.tgSendPath, text));
      if (result === "sent") bb.log.info(`daily limit warning sent for ${day}`);
    } catch (error) {
      bb.log.warn(`daily limit warning for ${day}: ${errorText(error)}`);
    }
  }

  bb.cli.register({
    name: "budget",
    summary: "Token spend of the agents per day",
    commands: [
      { name: "today", summary: "Totals for today per agent and kind", usage: "bb budget today" },
      { name: "week", summary: "Totals for the last 7 days per agent and kind", usage: "bb budget week" },
    ],
    async run(argv) {
      const [command] = argv;
      if (command !== "today" && command !== "week") return { exitCode: 1, stderr: "Usage: bb budget today | week" };
      const config = await settings.get();
      const warning = ingest(config.metricsPath, config.timezone);
      const days = lastDays(Date.now(), command === "today" ? 1 : 7, config.timezone);
      const title = command === "today"
        ? `${days[0]} (${config.timezone})`
        : `${days.at(-1)} … ${days[0]} (${config.timezone})`;
      let out = report(title, store.rows(days), command === "today" ? config.dailyLimit : null);
      if (command === "week") {
        const perDay = days.map((day) => `${day}  ${store.agents([day]).reduce((n, a) => n + a.billable, 0).toLocaleString("en-US")}`);
        out += `\n\nbillable per day:\n${perDay.join("\n")}`;
      }
      if (command === "today") {
        const sentAt = store.alertSentAt(days[0]);
        if (sentAt) out += `\nwarning sent at ${new Date(sentAt).toISOString()}`;
      }
      if (warning) out += `\n\nwarning: ${warning}`;
      return { exitCode: 0, stdout: out };
    },
  });

  bb.background.schedule("ingest", "*/10 * * * *", tick);
  tick().catch((error) => bb.log.warn(`first tick: ${errorText(error)}`));
}
