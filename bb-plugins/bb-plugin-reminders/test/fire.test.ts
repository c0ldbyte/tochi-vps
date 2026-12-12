import assert from "node:assert/strict";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import Database from "better-sqlite3";
import { fireDue, fireKey, type Sender } from "../src/fire.ts";
import { plan } from "../src/schedule.ts";
import { MIGRATIONS, createStore } from "../src/store.ts";

const T0 = Date.UTC(2026, 11, 11, 2, 0, 0); // 10:00 SG

/** Opens the same file each time: a new handle + store stands in for a plugin restart. */
function openStore(path: string) {
  const db = new Database(path);
  db.exec("CREATE TABLE IF NOT EXISTS _m (id INTEGER PRIMARY KEY)");
  MIGRATIONS.forEach((sql, id) => {
    if (!db.prepare("SELECT 1 FROM _m WHERE id = ?").get(id)) {
      db.exec(sql);
      db.prepare("INSERT INTO _m (id) VALUES (?)").run(id);
    }
  });
  return { db, store: createStore(db) };
}
const tempDb = () => join(mkdtempSync(join(tmpdir(), "reminders-")), "data.db");

/** Telegram as tg-send sees it: a request key that was delivered is not delivered again. */
function fakeTelegram() {
  const delivered = new Map<string, string>();
  const calls: string[] = [];
  const send: Sender = async (key, text) => {
    calls.push(key);
    if (!delivered.has(key)) delivered.set(key, text);
  };
  return { delivered, calls, send };
}

test("due once-reminder is sent once and becomes done; not due is not sent", async () => {
  const { store } = openStore(tempDb());
  const tg = fakeTelegram();
  const id = store.add("тест", plan({ in: "2m" }, T0), "cli", T0);
  assert.deepEqual(await fireDue(store, tg.send, () => T0 + 60_000), { sent: 0, failed: 0, retrying: 0 });
  assert.deepEqual(await fireDue(store, tg.send, () => T0 + 120_000), { sent: 1, failed: 0, retrying: 0 });
  assert.deepEqual(await fireDue(store, tg.send, () => T0 + 150_000), { sent: 0, failed: 0, retrying: 0 });
  assert.equal(tg.calls.length, 1);
  assert.deepEqual([...tg.delivered.values()], ["⏰ тест"]);
  assert.equal(store.get(id)!.status, "done");
  assert.equal(store.list(true)[0].sent, 1);
});

test("AC5: restart after send but before it was recorded → delivered exactly once", async () => {
  const path = tempDb();
  const first = openStore(path);
  const tg = fakeTelegram();
  const id = first.store.add("ровно один раз", plan({ in: "1m" }, T0), "cli", T0);
  const at = T0 + 60_000;
  // The plugin is disposed while tg-send runs: Telegram got it, the store never heard back.
  const dying: Sender = async (key, text) => {
    await tg.send(key, text);
    first.db.close();
    throw new Error("plugin disposed");
  };
  await assert.rejects(fireDue(first.store, dying, () => at));

  const second = openStore(path);
  const fire = second.store.fired(id, at);
  assert.equal(fire?.status, "pending", "the firing was claimed before sending");
  assert.deepEqual(await fireDue(second.store, tg.send, () => at + 30_000), { sent: 1, failed: 0, retrying: 0 });
  await fireDue(second.store, tg.send, () => at + 60_000);

  assert.equal(tg.delivered.size, 1, "one message in Telegram");
  assert.deepEqual(new Set(tg.calls), new Set([fireKey({ id, next_at: at })]), "the retry reused the same request key");
  assert.equal(second.store.get(id)!.status, "done");
});

test("AC5: restart after the firing was recorded sent but before advancing → no second send", async () => {
  const path = tempDb();
  const first = openStore(path);
  const tg = fakeTelegram();
  const id = first.store.add("x", plan({ cron: "0 9 * * *" }, T0), "cli", T0);
  const reminder = first.store.get(id)!;
  const at = reminder.next_at!;
  first.store.claim(reminder, at);
  first.db.prepare("UPDATE fired SET status = 'sent' WHERE reminder_id = ?").run(id); // crash right here
  first.db.close();

  const second = openStore(path);
  await fireDue(second.store, tg.send, () => at + 10_000);
  assert.equal(tg.calls.length, 0);
  assert.equal(second.store.get(id)!.next_at, at + 86_400_000, "moved to the next day");
});

test("failed send is retried, after 3 attempts the reminder is failed and listed", async () => {
  const { store } = openStore(tempDb());
  let calls = 0;
  const broken: Sender = async () => { calls++; throw new Error("tg-send: Bot API отказал"); };
  const id = store.add("сломано", plan({ in: "1m" }, T0), "cli", T0);
  const at = T0 + 60_000;
  assert.deepEqual(await fireDue(store, broken, () => at), { sent: 0, failed: 0, retrying: 1 });
  assert.deepEqual(await fireDue(store, broken, () => at + 30_000), { sent: 0, failed: 0, retrying: 1 });
  assert.deepEqual(await fireDue(store, broken, () => at + 60_000), { sent: 0, failed: 1, retrying: 0 });
  assert.deepEqual(await fireDue(store, broken, () => at + 90_000), { sent: 0, failed: 0, retrying: 0 });
  assert.equal(calls, 3);
  const [row] = store.list();
  assert.equal(row.id, id);
  assert.equal(row.status, "failed");
  assert.match(row.last_error!, /Bot API отказал/);
});

test("a failure followed by success sends once", async () => {
  const { store } = openStore(tempDb());
  const tg = fakeTelegram();
  let first = true;
  const flaky: Sender = async (key, text) => {
    if (first) { first = false; throw new Error("timeout"); }
    await tg.send(key, text);
  };
  const id = store.add("x", plan({ in: "1m" }, T0), "cli", T0);
  await fireDue(store, flaky, () => T0 + 60_000);
  await fireDue(store, flaky, () => T0 + 90_000);
  assert.equal(tg.delivered.size, 1);
  assert.equal(store.get(id)!.status, "done");
});

test("cron: each firing has its own key; after an outage only one catch-up", async () => {
  const { store } = openStore(tempDb());
  const tg = fakeTelegram();
  const id = store.add("каждые 15 минут", plan({ cron: "*/15 * * * *" }, T0), "cli", T0);
  await fireDue(store, tg.send, () => T0 + 15 * 60_000);
  await fireDue(store, tg.send, () => T0 + 30 * 60_000);
  assert.equal(tg.delivered.size, 2);
  // 3 hours down: one catch-up for the missed slot, then the next future slot
  await fireDue(store, tg.send, () => T0 + 210 * 60_000 + 5_000);
  await fireDue(store, tg.send, () => T0 + 210 * 60_000 + 35_000);
  assert.equal(tg.delivered.size, 3);
  assert.equal(store.get(id)!.next_at, T0 + 225 * 60_000);
  assert.equal(store.get(id)!.status, "active");
});

test("cancel stops an active reminder", async () => {
  const { store } = openStore(tempDb());
  const tg = fakeTelegram();
  const id = store.add("x", plan({ in: "1m" }, T0), "cli", T0);
  assert.equal(store.cancel(id), true);
  assert.equal(store.cancel(id), false);
  await fireDue(store, tg.send, () => T0 + 120_000);
  assert.equal(tg.calls.length, 0);
  assert.deepEqual(store.list(), []);
});
