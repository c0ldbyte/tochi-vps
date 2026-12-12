// Plain-text tables for `bb budget` and the Telegram warning.

import { billable, type Usage } from "./agg.ts";
import type { AgentTotal, TotalRow } from "./store.ts";

export const fmt = (n: number) => Math.round(n).toLocaleString("en-US");

const sum = (items: Usage[]) => items.reduce((acc, u) => ({
  input: acc.input + u.input, cacheRead: acc.cacheRead + u.cacheRead,
  cacheWrite: acc.cacheWrite + u.cacheWrite, output: acc.output + u.output,
}), { input: 0, cacheRead: 0, cacheWrite: 0, output: 0 });

function table(header: string[], body: string[][]): string {
  const widths = header.map((h, i) => Math.max(h.length, ...body.map((row) => row[i].length)));
  const line = (row: string[]) => row.map((cell, i) => (i < 2 ? cell.padEnd(widths[i]) : cell.padStart(widths[i]))).join("  ").trimEnd();
  return [line(header), ...body.map(line)].join("\n");
}

const HEADER = ["agent", "kind", "turns", "input", "cacheWrite", "output", "billable", "cacheRead"];
const cells = (slug: string, kind: string, turns: number, u: Usage) =>
  [slug, kind, fmt(turns), fmt(u.input), fmt(u.cacheWrite), fmt(u.output), fmt(billable(u)), fmt(u.cacheRead)];

/** Per agent and kind, a subtotal per agent with several kinds, and the grand total against the limit. */
export function report(title: string, rows: TotalRow[], limit: number | null): string {
  if (rows.length === 0) return `${title}\nno token lines yet`;
  const body: string[][] = [];
  const slugs = [...new Set(rows.map((r) => r.slug))];
  const bill = (slug: string) => billable(sum(rows.filter((r) => r.slug === slug)));
  slugs.sort((a, b) => bill(b) - bill(a) || a.localeCompare(b));
  for (const slug of slugs) {
    const own = rows.filter((r) => r.slug === slug);
    for (const r of own) body.push(cells(slug, r.kind, r.turns, r));
    if (own.length > 1) body.push(cells(slug, "all", own.reduce((n, r) => n + r.turns, 0), sum(own)));
  }
  const total = sum(rows);
  body.push(cells("TOTAL", "", rows.reduce((n, r) => n + r.turns, 0), total));
  const lines = [title, table(HEADER, body)];
  if (limit !== null) {
    const share = limit > 0 ? ` (${((billable(total) / limit) * 100).toFixed(1)}% of limit)` : "";
    lines.push(`billable = input + cacheWrite + output: ${fmt(billable(total))} / limit ${fmt(limit)}${share}`);
  }
  return lines.join("\n\n");
}

/** Telegram warning: total, limit and the top 3 agents. */
export function alertText(day: string, total: number, limit: number, top: AgentTotal[]): string {
  const lines = [
    `**Токены: дневной лимит превышен**`,
    `${day}: ${fmt(total)} при лимите ${fmt(limit)} (input + cacheWrite + output).`,
    "",
    "**Топ агентов**",
    ...top.slice(0, 3).map((a, i) => `${i + 1}. ${a.slug} — ${fmt(a.billable)} (${fmt(a.turns)} ходов)`),
    "",
    "Подробно: `bb budget today`",
  ];
  return lines.join("\n");
}
