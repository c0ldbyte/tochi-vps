// When a reminder fires: --at (ISO or HH:MM in a timezone), --in (2m, 1h30m), --cron (5 fields).

import { CronExpressionParser } from "cron-parser";

export const DEFAULT_TZ = process.env.TZ || "UTC";

export type Kind = "once" | "cron";
export type Plan = { kind: Kind; spec: string; tz: string; nextAt: number };
export type When = { at?: string; in?: string; cron?: string; tz?: string };

const MINUTE = 60_000;
const UNIT_MS: Record<string, number> = { s: 1000, m: MINUTE, h: 60 * MINUTE, d: 24 * 60 * MINUTE, w: 7 * 24 * 60 * MINUTE };

export function checkTz(tz: string): string {
  try {
    new Intl.DateTimeFormat("en-US", { timeZone: tz });
    return tz;
  } catch {
    throw new Error(`неизвестный часовой пояс: ${tz}`);
  }
}

/** Wall-clock parts of an instant in a timezone. */
export function wallClock(at: number, tz: string) {
  const parts = new Intl.DateTimeFormat("en-US", {
    timeZone: tz, hourCycle: "h23", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit",
  }).formatToParts(new Date(at));
  const get = (type: string) => Number(parts.find((part) => part.type === type)!.value);
  return { year: get("year"), month: get("month"), day: get("day"), hour: get("hour"), minute: get("minute"), second: get("second") };
}

function offsetMs(at: number, tz: string): number {
  const w = wallClock(at, tz);
  return Date.UTC(w.year, w.month - 1, w.day, w.hour, w.minute, w.second) - Math.floor(at / 1000) * 1000;
}

/** UTC ms of a wall-clock time in a timezone (day overflow is normalised by Date.UTC). */
export function zonedToUtc(year: number, month: number, day: number, hour: number, minute: number, second: number, tz: string): number {
  const guess = Date.UTC(year, month - 1, day, hour, minute, second);
  const first = guess - offsetMs(guess, tz);
  return guess - offsetMs(first, tz);
}

/** "2m", "1h30m", "90s", "2d" → ms. */
export function parseDuration(value: string): number {
  const text = value.trim().toLowerCase();
  if (!/^(\d+[smhdw])+$/.test(text)) throw new Error(`не понял длительность «${value}»: нужно вроде 2m, 1h30m, 2d`);
  let total = 0;
  for (const [, amount, unit] of text.matchAll(/(\d+)([smhdw])/g)) total += Number(amount) * UNIT_MS[unit];
  if (total <= 0) throw new Error("длительность должна быть больше нуля");
  return total;
}

/** ISO with offset as is; ISO without offset or HH:MM in `tz`. A past HH:MM means tomorrow. */
export function parseAt(value: string, tz: string, now: number): number {
  const text = value.trim();
  const clock = text.match(/^(\d{1,2}):(\d{2})$/);
  if (clock) {
    const [hour, minute] = [Number(clock[1]), Number(clock[2])];
    if (hour > 23 || minute > 59) throw new Error(`нет такого времени: ${value}`);
    const today = wallClock(now, tz);
    const at = zonedToUtc(today.year, today.month, today.day, hour, minute, 0, tz);
    return at > now ? at : zonedToUtc(today.year, today.month, today.day + 1, hour, minute, 0, tz);
  }
  const local = text.match(/^(\d{4})-(\d{2})-(\d{2})[T ](\d{2}):(\d{2})(?::(\d{2}))?$/);
  let at: number;
  if (local) {
    const [, y, mo, d, h, mi, s] = local;
    at = zonedToUtc(Number(y), Number(mo), Number(d), Number(h), Number(mi), Number(s ?? 0), tz);
  } else if (/^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}(:\d{2}(\.\d+)?)?(Z|[+-]\d{2}:?\d{2})$/i.test(text)) {
    at = Date.parse(text.replace(" ", "T"));
  } else {
    throw new Error(`не понял время «${value}»: нужно HH:MM или ISO (2026-12-11T09:00, можно с +03:00)`);
  }
  if (!Number.isFinite(at)) throw new Error(`не понял время «${value}»`);
  if (at <= now) throw new Error(`время ${value} уже прошло`);
  return at;
}

/** First cron time strictly after `after`, in `tz`. */
export function nextCron(expr: string, tz: string, after: number): number {
  if (expr.trim().split(/\s+/).length !== 5) throw new Error(`cron из 5 полей (мин час день месяц день_недели): «${expr}»`);
  try {
    return CronExpressionParser.parse(expr, { currentDate: new Date(after), tz }).next().getTime();
  } catch (error) {
    throw new Error(`не понял cron «${expr}»: ${error instanceof Error ? error.message : String(error)}`);
  }
}

/** Exactly one of at / in / cron. */
export function plan(when: When, now: number, defaultTz = DEFAULT_TZ): Plan {
  const tz = checkTz(when.tz?.trim() || defaultTz);
  const given = [when.at, when.in, when.cron].filter((value) => value !== undefined && value.trim() !== "");
  if (given.length !== 1) throw new Error("нужно ровно одно из: --at, --in, --cron");
  if (when.in?.trim()) return { kind: "once", spec: `in ${when.in.trim()}`, tz, nextAt: now + parseDuration(when.in) };
  if (when.at?.trim()) return { kind: "once", spec: `at ${when.at.trim()}`, tz, nextAt: parseAt(when.at, tz, now) };
  const expr = when.cron!.trim();
  return { kind: "cron", spec: expr, tz, nextAt: nextCron(expr, tz, now) };
}

/** "2026-12-11 09:00 (UTC)". */
export function formatAt(at: number, tz: string): string {
  const w = wallClock(at, tz);
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${w.year}-${pad(w.month)}-${pad(w.day)} ${pad(w.hour)}:${pad(w.minute)} (${tz})`;
}
