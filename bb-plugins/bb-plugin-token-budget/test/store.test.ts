import assert from "node:assert/strict";
import { appendFileSync, renameSync, writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { SG, line, openStore, tempDir, turn } from "./helpers.ts";

test("sums per day, agent and kind; second ingest reads only new lines", () => {
  const dir = tempDir();
  const metrics = join(dir, "metrics.jsonl");
  writeFileSync(metrics,
    turn("2026-12-10T10:00:00Z", "tochi", "desk-turn", 100, 10, 1, 1000) +
    turn("2026-12-10T17:00:00Z", "tochi", "desk-turn", 200, 20, 2, 2000) +
    turn("2026-12-10T17:30:00Z", "tochi", "worker-turn", 300, 30, 3) +
    line({ at: "2026-12-10T17:31:00Z", slug: "tochi", kind: "context", usedTokens: 9 }) +
    turn("2026-12-10T18:00:00Z", "money", "desk-turn", 50));
  const { store } = openStore(join(dir, "data.db"));
  assert.deepEqual(store.ingest(metrics, SG), { lines: 5, added: 4, reset: false });
  assert.deepEqual(store.ingest(metrics, SG), { lines: 0, added: 0, reset: false });

  const today = store.agents(["2026-12-11"]);
  assert.deepEqual(today.map((a) => [a.slug, a.billable, a.turns]), [["tochi", 555, 2], ["money", 50, 1]]);
  assert.equal(store.agents(["2026-12-10"])[0].billable, 111);
  assert.equal(store.rows(["2026-12-11"]).find((r) => r.slug === "tochi" && r.kind === "desk-turn")!.cacheRead, 2000);

  appendFileSync(metrics, turn("2026-12-10T19:00:00Z", "money", "desk-turn", 7));
  assert.equal(store.ingest(metrics, SG).added, 1);
  assert.equal(store.agents(["2026-12-11"]).find((a) => a.slug === "money")!.billable, 57);
});

test("a half-written last line waits for its newline", () => {
  const dir = tempDir();
  const metrics = join(dir, "metrics.jsonl");
  const full = turn("2026-12-10T17:00:00Z", "tochi", "desk-turn", 40);
  writeFileSync(metrics, turn("2026-12-10T17:00:00Z", "tochi", "desk-turn", 10) + full.slice(0, 20));
  const { store } = openStore(join(dir, "data.db"));
  assert.equal(store.ingest(metrics, SG).added, 1);
  appendFileSync(metrics, full.slice(20));
  assert.equal(store.ingest(metrics, SG).added, 1);
  assert.equal(store.agents(["2026-12-11"])[0].billable, 50);
});

test("cursor survives a restart and resets when the file shrinks or is replaced", () => {
  const dir = tempDir();
  const metrics = join(dir, "metrics.jsonl");
  const dbPath = join(dir, "data.db");
  writeFileSync(metrics, turn("2026-12-10T17:00:00Z", "a", "desk-turn", 10) + turn("2026-12-10T17:01:00Z", "a", "desk-turn", 10));
  let opened = openStore(dbPath);
  opened.store.ingest(metrics, SG);
  opened.db.close();

  opened = openStore(dbPath);
  assert.equal(opened.store.ingest(metrics, SG).added, 0, "restart does not read old lines again");

  writeFileSync(metrics, turn("2026-12-10T17:02:00Z", "a", "desk-turn", 5));
  assert.deepEqual(opened.store.ingest(metrics, SG), { lines: 1, added: 1, reset: true });
  assert.equal(opened.store.agents(["2026-12-11"])[0].billable, 25);

  const rotated = join(dir, "new.jsonl");
  writeFileSync(rotated, turn("2026-12-10T17:03:00Z", "a", "desk-turn", 1).repeat(5));
  renameSync(rotated, metrics);
  assert.deepEqual(opened.store.ingest(metrics, SG), { lines: 5, added: 5, reset: true });
});

test("missing metrics file throws (caller logs it) and keeps the cursor", () => {
  const dir = tempDir();
  const { store } = openStore(join(dir, "data.db"));
  assert.throws(() => store.ingest(join(dir, "nope.jsonl"), SG), /ENOENT/);
  assert.equal(store.cursor(), null);
});
