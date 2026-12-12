import assert from "node:assert/strict";
import { mkdirSync, mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { MAX_LINE_CHARS, clampLimit, excerpt, formatHits, search } from "../src/search.ts";

function kb() {
  const root = mkdtempSync(join(tmpdir(), "kb-search-"));
  writeFileSync(join(root, "decisions-log.md"), "- 2026-01-01 [a/b] Example договор подписан.\n- other line\n");
  mkdirSync(join(root, "work"));
  writeFileSync(join(root, "work", "notes.md"), "intro\nEXAMPLE invoice sent\nexample договор продлён\n");
  writeFileSync(join(root, "work", "data.txt"), "example in a text file\n");
  mkdirSync(join(root, ".git"));
  writeFileSync(join(root, ".git", "x.md"), "example in git\n");
  return root;
}

test("search finds lines in Markdown only, case-insensitive, with paths and line numbers", async () => {
  const hits = await search(kb(), "Example");
  assert.deepEqual(hits.map((h) => `${h.path}:${h.line}`), ["decisions-log.md:1", "work/notes.md:2", "work/notes.md:3"]);
  assert.match(formatHits(hits).split("\n")[1], /^work\/notes\.md:2:EXAMPLE invoice sent$/);
});

test("all words must occur in the line", async () => {
  const hits = await search(kb(), "example договор");
  assert.deepEqual(hits.map((h) => h.path), ["decisions-log.md", "work/notes.md"]);
  assert.deepEqual(await search(kb(), "   "), []);
});

test("limit is clamped to 1..20 and stops the scan", async () => {
  const root = mkdtempSync(join(tmpdir(), "kb-search-"));
  writeFileSync(join(root, "big.md"), Array.from({ length: 50 }, (_, i) => `match ${i}`).join("\n"));
  assert.equal((await search(root, "match", 3)).length, 3);
  assert.equal((await search(root, "match", 500)).length, 20);
  assert.equal((await search(root, "match")).length, 10);
  assert.equal(clampLimit(0), 10);
});

test("files over 2 MB are skipped except decisions-log.md", async () => {
  const root = mkdtempSync(join(tmpdir(), "kb-search-"));
  const big = "filler line\n".repeat(200_000) + "needle here\n";
  writeFileSync(join(root, "huge.md"), big);
  writeFileSync(join(root, "decisions-log.md"), big);
  const hits = await search(root, "needle");
  assert.deepEqual(hits.map((h) => h.path), ["decisions-log.md"]);
  assert.equal(hits[0].line, 200_001);
});

test("long lines are cut to 300 chars around the match", () => {
  const line = "x".repeat(1000) + " needle " + "y".repeat(1000);
  const out = excerpt(line, "needle");
  assert.ok(out.length <= MAX_LINE_CHARS);
  assert.ok(out.includes("needle"));
  assert.equal(excerpt("short line", "short"), "short line");
});
