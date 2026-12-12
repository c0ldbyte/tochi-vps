// argv of `bb remind …` → a command. Kept apart from server.ts so it is testable.

import type { When } from "./schedule.ts";

export type Command =
  | { name: "add"; text: string; when: When }
  | { name: "list"; all: boolean }
  | { name: "cancel"; id: number };

export const USAGE = [
  'bb remind add "<текст>" --at <HH:MM|ISO> [--tz <пояс>]',
  'bb remind add "<текст>" --in <2m|1h30m|2d>',
  'bb remind add "<текст>" --cron "<мин час день месяц день_недели>" [--tz <пояс>]',
  "bb remind list [--all]",
  "bb remind cancel <id>",
].join("\n");

const FLAGS = new Set(["--at", "--in", "--cron", "--tz"]);

export function parseArgs(argv: string[]): Command {
  const [name, ...rest] = argv;
  if (name === "list") return { name: "list", all: rest.includes("--all") };
  if (name === "cancel") {
    const id = Number(rest[0]);
    if (!Number.isInteger(id) || id <= 0) throw new Error("нужен id: bb remind cancel <id>");
    return { name: "cancel", id };
  }
  if (name !== "add") throw new Error(USAGE);
  const when: When = {};
  const words: string[] = [];
  for (let i = 0; i < rest.length; i++) {
    const arg = rest[i];
    const [flag, inline] = arg.startsWith("--") && arg.includes("=") ? [arg.slice(0, arg.indexOf("=")), arg.slice(arg.indexOf("=") + 1)] : [arg, undefined];
    if (!FLAGS.has(flag)) {
      words.push(arg);
      continue;
    }
    const value = inline ?? rest[++i];
    if (value === undefined) throw new Error(`после ${flag} нужно значение`);
    when[flag.slice(2) as keyof When] = value;
  }
  const text = words.join(" ").trim();
  if (!text) throw new Error("нужен текст напоминания");
  return { name: "add", text, when };
}
