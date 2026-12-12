// Everything durable lives in the plugin's own SQLite database:
// totals per (day, slug, kind), the metrics cursor and one alert claim per day.

import type Database from "better-sqlite3";
import { billable, parseLine, readNewLines, type Cursor, type Usage } from "./agg.ts";

export const MIGRATIONS = [
  `CREATE TABLE totals (
    day TEXT NOT NULL, slug TEXT NOT NULL, kind TEXT NOT NULL, turns INTEGER NOT NULL DEFAULT 0,
    input INTEGER NOT NULL DEFAULT 0, cache_read INTEGER NOT NULL DEFAULT 0,
    cache_write INTEGER NOT NULL DEFAULT 0, output INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (day, slug, kind))`,
  `CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL)`,
  `CREATE TABLE alerts (day TEXT PRIMARY KEY, total INTEGER NOT NULL, claimed_at INTEGER NOT NULL, sent_at INTEGER)`,
];

export type TotalRow = Usage & { slug: string; kind: string; turns: number };
export type AgentTotal = Usage & { slug: string; turns: number; billable: number };

const CURSOR_KEY = "cursor";

export function createStore(db: Database.Database, now: () => number = Date.now) {
  const getState = db.prepare<[string], { value: string }>("SELECT value FROM state WHERE key = ?");
  const setState = db.prepare("INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value");
  const addTotal = db.prepare(`INSERT INTO totals (day, slug, kind, turns, input, cache_read, cache_write, output)
    VALUES (@day, @slug, @kind, 1, @input, @cacheRead, @cacheWrite, @output)
    ON CONFLICT(day, slug, kind) DO UPDATE SET turns = turns + 1, input = input + excluded.input,
      cache_read = cache_read + excluded.cache_read, cache_write = cache_write + excluded.cache_write,
      output = output + excluded.output`);

  const cursor = (): Cursor | null => {
    const raw = getState.get(CURSOR_KEY)?.value;
    return raw ? (JSON.parse(raw) as Cursor) : null;
  };

  /** Reads lines added since the last call and adds them to the totals in one transaction. */
  function ingest(path: string, timeZone: string) {
    const read = readNewLines(path, cursor());
    let added = 0;
    db.transaction(() => {
      for (const line of read.lines) {
        const row = parseLine(line, timeZone);
        if (!row) continue;
        addTotal.run(row);
        added++;
      }
      setState.run(CURSOR_KEY, JSON.stringify(read.cursor));
    })();
    return { lines: read.lines.length, added, reset: read.reset };
  }

  /** Totals per agent and kind over the days. */
  function rows(days: string[]): TotalRow[] {
    if (days.length === 0) return [];
    return db.prepare(`SELECT slug, kind, SUM(turns) AS turns, SUM(input) AS input, SUM(cache_read) AS cacheRead,
        SUM(cache_write) AS cacheWrite, SUM(output) AS output
      FROM totals WHERE day IN (${days.map(() => "?").join(",")}) GROUP BY slug, kind ORDER BY slug, kind`)
      .all(...days) as TotalRow[];
  }

  /** Totals per agent over the days, biggest billable first. */
  function agents(days: string[]): AgentTotal[] {
    const bySlug = new Map<string, AgentTotal>();
    for (const row of rows(days)) {
      const agent = bySlug.get(row.slug) ?? { slug: row.slug, turns: 0, input: 0, cacheRead: 0, cacheWrite: 0, output: 0, billable: 0 };
      agent.turns += row.turns;
      agent.input += row.input;
      agent.cacheRead += row.cacheRead;
      agent.cacheWrite += row.cacheWrite;
      agent.output += row.output;
      agent.billable = billable(agent);
      bySlug.set(row.slug, agent);
    }
    return [...bySlug.values()].sort((a, b) => b.billable - a.billable || a.slug.localeCompare(b.slug));
  }

  return {
    cursor,
    ingest,
    rows,
    agents,
    /** True only for the first claim of the day: the claim is what makes the alert once per day. */
    claimAlert: (day: string, total: number) =>
      db.prepare("INSERT OR IGNORE INTO alerts (day, total, claimed_at) VALUES (?, ?, ?)").run(day, total, now()).changes === 1,
    markAlertSent: (day: string) => { db.prepare("UPDATE alerts SET sent_at = ? WHERE day = ?").run(now(), day); },
    /** A failed send gives the day back so the next tick tries again. */
    releaseAlert: (day: string) => { db.prepare("DELETE FROM alerts WHERE day = ? AND sent_at IS NULL").run(day); },
    alertSentAt: (day: string) =>
      (db.prepare("SELECT sent_at FROM alerts WHERE day = ?").get(day) as { sent_at: number | null } | undefined)?.sent_at ?? null,
  };
}

export type Store = ReturnType<typeof createStore>;
