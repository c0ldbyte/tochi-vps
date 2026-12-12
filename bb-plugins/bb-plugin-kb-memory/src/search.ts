// Line search over the Markdown files of the knowledge base.
// Streams every file line by line, so a large log is never held whole,
// and returns matching lines only, never whole files.

import { createReadStream } from "node:fs";
import { readdir, stat } from "node:fs/promises";
import { join, relative } from "node:path";
import { createInterface } from "node:readline";

export const MAX_LIMIT = 20;
export const DEFAULT_LIMIT = 10;
export const MAX_LINE_CHARS = 300;
export const MAX_FILE_BYTES = 2 * 1024 * 1024;
/** Read in full even when larger than MAX_FILE_BYTES. */
export const ALWAYS_READ = "decisions-log.md";

export type Hit = { path: string; line: number; text: string };

/** Lowercase terms; every term must occur in a line (AND). */
export function terms(query: string): string[] {
  return query.toLowerCase().split(/\s+/).filter(Boolean);
}

export function clampLimit(limit: number | undefined): number {
  if (!limit || !Number.isFinite(limit) || limit < 1) return DEFAULT_LIMIT;
  return Math.min(Math.floor(limit), MAX_LIMIT);
}

/** Cut a long line to MAX_LINE_CHARS, keeping the first match in view. */
export function excerpt(line: string, firstTerm: string): string {
  const text = line.trim();
  if (text.length <= MAX_LINE_CHARS) return text;
  const at = Math.max(0, text.toLowerCase().indexOf(firstTerm));
  const start = Math.max(0, Math.min(at - 100, text.length - MAX_LINE_CHARS));
  const cut = text.slice(start, start + MAX_LINE_CHARS - 2);
  return `${start > 0 ? "…" : ""}${cut}…`;
}

/** Markdown files under root, sorted, skipping dot directories. */
export async function markdownFiles(root: string): Promise<string[]> {
  const out: string[] = [];
  async function walk(dir: string) {
    const entries = await readdir(dir, { withFileTypes: true });
    entries.sort((a, b) => a.name.localeCompare(b.name));
    for (const entry of entries) {
      if (entry.name.startsWith(".")) continue;
      const path = join(dir, entry.name);
      if (entry.isDirectory()) await walk(path);
      else if (entry.isFile() && entry.name.endsWith(".md")) out.push(path);
    }
  }
  await walk(root);
  return out;
}

export async function search(root: string, query: string, limit?: number): Promise<Hit[]> {
  const words = terms(query);
  if (words.length === 0) return [];
  const max = clampLimit(limit);
  const hits: Hit[] = [];
  for (const file of await markdownFiles(root)) {
    const rel = relative(root, file);
    if (rel !== ALWAYS_READ && (await stat(file)).size > MAX_FILE_BYTES) continue;
    const input = createReadStream(file, "utf8");
    try {
      let n = 0;
      for await (const line of createInterface({ input, crlfDelay: Infinity })) {
        n++;
        const lower = line.toLowerCase();
        if (!words.every((w) => lower.includes(w))) continue;
        hits.push({ path: rel, line: n, text: excerpt(line, words[0]) });
        if (hits.length >= max) return hits;
      }
    } finally {
      input.destroy();
    }
  }
  return hits;
}

export function formatHits(hits: Hit[]): string {
  return hits.map((h) => `${h.path}:${h.line}:${h.text}`).join("\n");
}
