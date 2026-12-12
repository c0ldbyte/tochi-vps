import assert from "node:assert/strict";
import { writeFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { checkAlert } from "../src/alert.ts";
import { SG, openStore, tempDir, turn } from "./helpers.ts";

function setup() {
  const dir = tempDir();
  const metrics = join(dir, "metrics.jsonl");
  writeFileSync(metrics,
    turn("2026-12-10T17:00:00Z", "tochi", "desk-turn", 100, 10, 1, 99999) +
    turn("2026-12-10T17:00:00Z", "money", "desk-turn", 50) +
    turn("2026-12-10T17:00:00Z", "home", "desk-turn", 20) +
    turn("2026-12-10T17:00:00Z", "fit", "desk-turn", 5));
  return { dir, metrics, dbPath: join(dir, "data.db") };
}

test("limit 1: one warning per day, also across ticks, parallel ticks and a restart", async () => {
  const { metrics, dbPath } = setup();
  const sent: string[] = [];
  const send = async (text: string) => { sent.push(text); };
  let opened = openStore(dbPath);
  opened.store.ingest(metrics, SG);

  assert.equal(await checkAlert(opened.store, "2026-12-11", 1, send), "sent");
  assert.equal(await checkAlert(opened.store, "2026-12-11", 1, send), "already");
  const parallel = await Promise.all([1, 2, 3].map(() => checkAlert(opened.store, "2026-12-11", 1, send)));
  assert.deepEqual(parallel, ["already", "already", "already"]);
  opened.db.close();

  opened = openStore(dbPath);
  assert.equal(await checkAlert(opened.store, "2026-12-11", 1, send), "already");
  assert.equal(sent.length, 1);
  assert.match(sent[0], /2026-12-11: 186 при лимите 1/);
  assert.match(sent[0], /1\. tochi — 111 \(1 ходов\)\n2\. money — 50 \(1 ходов\)\n3\. home — 20 \(1 ходов\)/);
  assert.doesNotMatch(sent[0], /fit/);
});

test("two ticks at the same moment send once", async () => {
  const { metrics, dbPath } = setup();
  const { store } = openStore(dbPath);
  store.ingest(metrics, SG);
  let sends = 0;
  const slow = () => new Promise<void>((resolve) => { sends++; setTimeout(resolve, 20); });
  const results = await Promise.all([checkAlert(store, "2026-12-11", 1, slow), checkAlert(store, "2026-12-11", 1, slow)]);
  assert.deepEqual(results.sort(), ["already", "sent"]);
  assert.equal(sends, 1);
});

test("under the limit: nothing; the next day gets its own warning", async () => {
  const { metrics, dbPath } = setup();
  const { store } = openStore(dbPath);
  store.ingest(metrics, SG);
  let sends = 0;
  const send = async () => { sends++; };
  assert.equal(await checkAlert(store, "2026-12-11", 3_000_000, send), "under");
  assert.equal(await checkAlert(store, "2026-12-11", 186, send), "under", "equal to the limit is not over it");
  assert.equal(await checkAlert(store, "2026-12-11", 185, send), "sent");
  writeFileSync(metrics, turn("2026-12-11T17:00:00Z", "tochi", "desk-turn", 10));
  store.ingest(metrics, SG);
  assert.equal(await checkAlert(store, "2026-12-12", 1, send), "sent");
  assert.equal(sends, 2);
});

test("failed send is retried on the next tick, then stays once", async () => {
  const { metrics, dbPath } = setup();
  const { store } = openStore(dbPath);
  store.ingest(metrics, SG);
  let calls = 0;
  const flaky = async () => { calls++; if (calls === 1) throw new Error("tg-send exited 1"); };
  await assert.rejects(checkAlert(store, "2026-12-11", 1, flaky), /tg-send/);
  assert.equal(store.alertSentAt("2026-12-11"), null);
  assert.equal(await checkAlert(store, "2026-12-11", 1, flaky), "sent");
  assert.equal(await checkAlert(store, "2026-12-11", 1, flaky), "already");
  assert.equal(calls, 2);
});
