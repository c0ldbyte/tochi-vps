// Parsing metrics.jsonl of the Agents plugin and reading only the new part of it.

import { closeSync, fstatSync, openSync, readSync } from "node:fs";

export type Usage = { input: number; cacheRead: number; cacheWrite: number; output: number };
export type MetricRow = Usage & { day: string; slug: string; kind: string };
export type Cursor = { offset: number; ino: number };

const TOKEN_FIELDS = ["input", "cacheRead", "cacheWrite", "output"] as const;
const DAY_MS = 24 * 60 * 60 * 1000;

/** What the limit counts: cache reads are cheap and excluded. */
export const billable = (u: Usage) => u.input + u.cacheWrite + u.output;

/** YYYY-MM-DD of the moment in the timezone. */
export function dayOf(ms: number, timeZone: string): string {
  return new Intl.DateTimeFormat("en-CA", { timeZone, year: "numeric", month: "2-digit", day: "2-digit" }).format(ms);
}

/** The last n days in the timezone, today first. */
export function lastDays(nowMs: number, n: number, timeZone: string): string[] {
  const days: string[] = [];
  for (let i = 0; days.length < n && i < n * 2; i++) {
    const day = dayOf(nowMs - i * DAY_MS, timeZone);
    if (!days.includes(day)) days.push(day);
  }
  return days;
}

const num = (value: unknown) => (typeof value === "number" && Number.isFinite(value) ? value : 0);

/** A metrics line with token fields, or null for everything else (context, start, broken JSON). */
export function parseLine(line: string, timeZone: string): MetricRow | null {
  let data: any;
  try {
    data = JSON.parse(line);
  } catch {
    return null;
  }
  if (!data || typeof data !== "object") return null;
  if (!TOKEN_FIELDS.some((field) => typeof data[field] === "number")) return null;
  const ms = Date.parse(data.at);
  if (Number.isNaN(ms)) return null;
  return {
    day: dayOf(ms, timeZone),
    slug: String(data.slug ?? "unknown"),
    kind: String(data.kind ?? "unknown"),
    input: num(data.input),
    cacheRead: num(data.cacheRead),
    cacheWrite: num(data.cacheWrite),
    output: num(data.output),
  };
}

/**
 * Complete lines written after the cursor. A file that is smaller than the cursor
 * or has another inode was truncated or rotated: read it from the start.
 * A last line without "\n" is still being written and stays for the next read.
 */
export function readNewLines(path: string, cursor: Cursor | null): { lines: string[]; cursor: Cursor; reset: boolean } {
  const fd = openSync(path, "r");
  try {
    const { size, ino } = fstatSync(fd);
    const reset = cursor !== null && (ino !== cursor.ino || size < cursor.offset);
    const offset = cursor && !reset ? cursor.offset : 0;
    if (size === offset) return { lines: [], cursor: { offset, ino }, reset };
    const buf = Buffer.alloc(size - offset);
    const read = readSync(fd, buf, 0, buf.length, offset);
    const end = buf.subarray(0, read).lastIndexOf(0x0a);
    if (end < 0) return { lines: [], cursor: { offset, ino }, reset };
    const lines = buf.subarray(0, end).toString("utf8").split("\n").filter((line) => line.trim());
    return { lines, cursor: { offset: offset + end + 1, ino }, reset };
  } finally {
    closeSync(fd);
  }
}
