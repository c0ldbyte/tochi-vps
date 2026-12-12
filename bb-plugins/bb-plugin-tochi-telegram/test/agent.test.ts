import assert from "node:assert/strict";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import Database from "better-sqlite3";
import { PENDING_CARD_MAX_MS, clientKey, decideEntry, deskThreadOf, planPage, type ChatEntry } from "../src/agent.ts";
import { deliver } from "../src/outbox.ts";
import { MIGRATIONS, createStore, type AgentEntryItem } from "../src/store.ts";

const OWNER = 111;
const GROUP = -500;
const KEY = "agent:tochi";
const T0 = Date.parse("2026-12-10T16:00:00.000Z");

function openStore(path: string, now: () => number = Date.now) {
  const db = new Database(path);
  db.exec("CREATE TABLE IF NOT EXISTS _m (id INTEGER PRIMARY KEY)");
  MIGRATIONS.forEach((sql, id) => {
    if (!db.prepare("SELECT 1 FROM _m WHERE id = ?").get(id)) {
      db.exec(sql);
      db.prepare("INSERT INTO _m (id) VALUES (?)").run(id);
    }
  });
  return { db, store: createStore(db, now) };
}
const tempDb = () => join(mkdtempSync(join(tmpdir(), "tochi-agent-")), "data.db");
const iso = (ms: number) => new Date(ms).toISOString();
const item = (extra: Partial<AgentEntryItem> = {}): AgentEntryItem =>
  ({ key: KEY, entryId: "c_000010", at: T0 + 10_000, text: "Готово", taskRef: null, consumesRoute: true, ...extra });

// ---------- which entries go out ----------

test("desk replies go out; the owner's own messages, relays and info notices do not", () => {
  const now = T0;
  assert.deepEqual(decideEntry({ id: "c_000003", ts: iso(now), kind: "agent", text: "Ответ", about: "t_1" }, now),
    { action: "send", text: "Ответ", taskRef: "t_1", consumesRoute: true });
  assert.equal(decideEntry({ id: "c_1", ts: iso(now), kind: "user", text: "привет", sender: { kind: "user" } }, now).action, "skip");
  assert.equal(decideEntry({ id: "c_1", ts: iso(now), kind: "agent", text: "для другого агента", answers: "kb" }, now).action, "skip");
  assert.equal(decideEntry({ id: "c_1", ts: iso(now), kind: "relay", dir: "in", text: "x" }, now).action, "skip");
  assert.equal(decideEntry({ id: "c_1", ts: iso(now), kind: "notice", level: "info", text: "waiting for approval" }, now).action, "skip");
  assert.deepEqual(decideEntry({ id: "c_1", ts: iso(now), kind: "notice", level: "error", text: "desk failed" }, now),
    { action: "send", text: "⚠️ desk failed", taskRef: null, consumesRoute: false });
});

test("task cards: results for the user go out, status lines and other agents' cards do not", () => {
  const now = T0;
  const card = (extra: Partial<ChatEntry>): ChatEntry =>
    ({ id: "c_000020", ts: iso(now), kind: "task", task: "t_1", event: "result", title: "Отчёт", text: "Итог", ...extra });
  assert.deepEqual(decideEntry(card({}), now), { action: "send", text: "✅ **Отчёт**\n\nИтог", taskRef: "t_1", consumesRoute: false });
  assert.deepEqual(decideEntry(card({ event: "failed", text: "" }), now),
    { action: "send", text: "❌ **Отчёт**", taskRef: "t_1", consumesRoute: false });
  for (const event of ["queued", "started", "stopped", "closed"]) assert.equal(decideEntry(card({ event }), now).action, "skip");
  assert.equal(decideEntry(card({ returnedTo: "kb" }), now).action, "skip");
  assert.equal(decideEntry(card({ event: "needs_you", askedOf: "kb" }), now).action, "skip");
  assert.equal(decideEntry(card({ event: "needs_you", askedBy: "agent" }), now).action, "skip");
  assert.equal(decideEntry(card({ event: "needs_you", cardId: "pint_1" }), now).action, "skip");
  assert.equal(decideEntry(card({ event: "needs_you", text: "Какой месяц?" }), now).action, "send");
});

test("a result card waits while the desk reply is pending; folded → skipped; stale → sent", () => {
  const card: ChatEntry = { id: "c_000020", ts: iso(T0), kind: "task", task: "t_1", event: "result", title: "X", text: "Y", compact: "pending" };
  assert.equal(decideEntry(card, T0 + 1000).action, "wait");
  assert.equal(decideEntry({ ...card, compact: "on" }, T0 + 1000).action, "skip");
  assert.equal(decideEntry({ ...card, compact: null }, T0 + 1000).action, "send");
  assert.equal(decideEntry(card, T0 + PENDING_CARD_MAX_MS + 1).action, "send");
});

test("planPage: skips entries at or before the cursor, holds the cursor before a waiting card", () => {
  const entries: ChatEntry[] = [
    { id: "c_000004", ts: iso(T0), kind: "agent", text: "старое" },
    { id: "c_000005", ts: iso(T0), kind: "user", text: "вопрос", sender: { kind: "user" } },
    { id: "c_000006", ts: iso(T0), kind: "agent", text: "ответ" },
    { id: "c_000007", ts: iso(T0), kind: "task", task: "t", event: "result", title: "T", compact: "pending" },
    { id: "c_000008", ts: iso(T0), kind: "agent", text: "после карточки", about: "t" },
  ];
  const plan = planPage(entries, 4, T0);
  assert.deepEqual(plan.sends.map((s) => s.entry.id), ["c_000006", "c_000008"]);
  assert.equal(plan.cursor, 6);
  assert.equal(plan.blocked, true);
  // Next pass: the card settled in full; it goes out, and the reply is a repeat the outbox ignores.
  const settled = entries.map((e) => (e.id === "c_000007" ? { ...e, compact: null } : e));
  const again = planPage(settled, plan.cursor, T0);
  assert.deepEqual(again.sends.map((s) => s.entry.id), ["c_000007", "c_000008"]);
  assert.equal(again.cursor, 8);
});

test("clientKey: chat.send format, same seed → same key", () => {
  assert.match(clientKey("tg:123"), /^ck_[a-z0-9]{16}$/);
  assert.equal(clientKey("tg:123"), clientKey("tg:123"));
  assert.notEqual(clientKey("tg:123"), clientKey("tg:124"));
});

test("deskThreadOf reads the front-desk thread from an agent entry's eventKey", () => {
  assert.equal(deskThreadOf({ id: "c_1", ts: "", kind: "agent", eventKey: "thr_demo01:example-t1:agent" }), "thr_demo01");
  assert.equal(deskThreadOf({ id: "c_1", ts: "", kind: "task", eventKey: "thr_demo02:x:failed" }), null);
});

// ---------- routing and dedupe in the store ----------

test("same entry twice → one row, also across a restart, and the route is consumed once", async () => {
  const path = tempDb();
  let first = openStore(path, () => T0);
  first.store.addRoute(KEY, OWNER, 1, true);
  first.store.enqueueAgentEntry(item(), OWNER);
  first.db.close();

  const second = openStore(path, () => T0 + 1);
  second.store.addRoute(KEY, GROUP, 77, false); // a newer group message, not answered yet
  second.store.enqueueAgentEntry(item({ at: T0 + 20_000 }), OWNER); // the same entry again
  const rows = second.store.pendingOutbox();
  assert.equal(rows.length, 1);
  assert.equal(rows[0].chat_id, OWNER);
  // The repeat did not eat the group route: the next desk reply goes to the group.
  second.store.enqueueAgentEntry(item({ entryId: "c_000011", at: T0 + 20_000, text: "в группу" }), OWNER);
  const group = second.store.pendingOutbox().find((r) => r.turn_id === "c_000011")!;
  assert.equal(group.chat_id, GROUP);
  assert.equal(group.reply_to, 77);
});

test("group question: the desk reply and later cards of its task go to the group, other entries to DM", () => {
  const { store } = openStore(tempDb(), () => T0);
  store.addRoute(KEY, GROUP, 42, false);
  store.enqueueAgentEntry(item({ entryId: "c_000010", text: "Ищу", taskRef: "t_1" }), OWNER);
  store.enqueueAgentEntry(item({ entryId: "c_000011", text: "✅ **T**", taskRef: "t_1", consumesRoute: false }), OWNER);
  store.enqueueAgentEntry(item({ entryId: "c_000012", text: "Итог", taskRef: "t_1" }), OWNER);
  store.enqueueAgentEntry(item({ entryId: "c_000013", text: "⚠️ сбой", consumesRoute: false }), OWNER);
  store.enqueueAgentEntry(item({ entryId: "c_000014", text: "сама по себе" }), OWNER);
  const chats = Object.fromEntries(store.pendingOutbox().map((r) => [r.turn_id, r.chat_id]));
  assert.deepEqual(chats, { c_000010: GROUP, c_000011: GROUP, c_000012: GROUP, c_000013: OWNER, c_000014: OWNER });
});

test("a route created after the entry is not consumed by it", () => {
  const { store } = openStore(tempDb(), () => T0 + 60_000);
  store.addRoute(KEY, GROUP, 42, false);
  store.enqueueAgentEntry(item({ at: T0 }), OWNER);
  assert.equal(store.pendingOutbox()[0].chat_id, OWNER);
});

test("markers: [[ack]] suppressed, choices → buttons whose token points back at the agent", () => {
  const { store } = openStore(tempDb(), () => T0);
  store.enqueueAgentEntry(item({ entryId: "c_000010", text: "[[ack]]" }), OWNER);
  store.enqueueAgentEntry(item({ entryId: "c_000011", text: "Как?\n[[choices: A | B]]" }), OWNER);
  const rows = store.pendingOutbox();
  assert.deepEqual(rows.map((r) => r.turn_id), ["c_000011"]);
  const keyboard = JSON.parse(rows[0].markup!).inline_keyboard;
  assert.equal(keyboard.length, 2);
  const token = store.token(keyboard[0][0].callback_data.slice(2))!;
  assert.equal(token.ref, KEY);
  assert.equal(token.value, "A");
});

test("turnOfMessage maps a sent Telegram message back to its chat entry", async () => {
  const { store } = openStore(tempDb(), () => T0);
  store.enqueueAgentEntry(item({ entryId: "c_000015" }), OWNER);
  await deliver(store, async () => ({ message_id: 900 }), store.pendingOutbox()[0]);
  assert.equal(store.turnOfMessage(KEY, OWNER, 900), "c_000015");
  assert.equal(store.turnOfMessage(KEY, OWNER, 901), null);
});
