import assert from "node:assert/strict";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import Database from "better-sqlite3";
import { GROUP_LIMIT, GUEST_MORE, acceptGuest, guestArticle, guestExcerpt, guestTitle, stripBotMention, type GuestTarget } from "../src/guest.ts";
import { buildPrompt } from "../src/ingress.ts";
import { deliver } from "../src/outbox.ts";
import { MIGRATIONS, createStore, type AgentEntryItem } from "../src/store.ts";

const OWNER = 111;
const KEY = "agent:tochi";
const T0 = Date.parse("2026-12-10T16:00:00.000Z");
const TARGET: GuestTarget = { queryId: "gq1", inlineId: "inl1", title: "Друзья" };

function openStore(path: string, now: () => number = () => T0) {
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
const tempDb = () => join(mkdtempSync(join(tmpdir(), "tochi-guest-")), "data.db");
const item = (extra: Partial<AgentEntryItem> = {}): AgentEntryItem =>
  ({ key: KEY, entryId: "c_000010", at: T0 + 10_000, text: "Ответ", taskRef: null, consumesRoute: true, ...extra });

function guestStore(path = tempDb()) {
  const opened = openStore(path);
  opened.store.addRoute(KEY, -900, 5, false, JSON.stringify(TARGET));
  return opened;
}

function recorder() {
  const guest: string[] = [];
  const dm: string[] = [];
  return {
    guest, dm,
    send: async (chat: number, part: { text: string }) => (assert.equal(chat, OWNER), dm.push(part.text), { message_id: 1000 + dm.length }),
    sendGuest: async (_t: GuestTarget, part: { text: string }) => (guest.push(part.text), true),
  };
}

test("only the owner's guest calls with a query id are taken", () => {
  const chat = { id: -900, type: "supergroup", title: "Друзья" };
  assert.equal(acceptGuest({ message_id: 1, chat, guest_query_id: "q", guest_bot_caller_user: { id: OWNER } }, OWNER), true);
  assert.equal(acceptGuest({ message_id: 1, chat, guest_query_id: "q", from: { id: OWNER } }, OWNER), true);
  assert.equal(acceptGuest({ message_id: 1, chat, guest_query_id: "q", guest_bot_caller_user: { id: 222 } }, OWNER), false);
  assert.equal(acceptGuest({ message_id: 1, chat, guest_bot_caller_user: { id: OWNER } }, OWNER), false);
});

test("guest title falls back to the person's name; the bot mention is removed", () => {
  assert.equal(guestTitle({ id: 5, type: "private", first_name: "Анна", last_name: "К" }), "Анна К");
  assert.equal(guestTitle({ id: 5, type: "private", username: "anna" }), "anna");
  assert.equal(guestTitle({ id: 5, type: "private" }), "5");
  assert.equal(stripBotMention("@dummy_owner_bot что скажешь?", "dummy_owner_bot"), "что скажешь?");
});

test("the guest prompt names the chat and asks for one short answer", () => {
  const prompt = buildPrompt({
    msg: { message_id: 1, chat: { id: -900, type: "guest", title: "Друзья" }, text: "куда идём?" },
    where: "guest", ownerId: OWNER, botUsername: "dummy_owner_bot", timezone: "UTC", date: new Date(T0), files: [], notes: [],
  });
  assert.match(prompt.split("\n")[0], /^\[Telegram · гость в чате «Друзья»\] от владельца/);
  assert.match(prompt, /куда идём\?/);
  assert.match(prompt, /Guest Mode\. Ответь одним сообщением/);
  assert.match(prompt, new RegExp(`до ${GROUP_LIMIT} знаков`));
});

test("guestExcerpt: short answers whole, long ones cut to the limit with the DM note", () => {
  assert.deepEqual(guestExcerpt("коротко"), { part: { text: "коротко", entities: [] }, shortened: false });
  const long = guestExcerpt("абв ".repeat(1000));
  assert.equal(long.shortened, true);
  assert.ok(long.part.text.endsWith(GUEST_MORE));
  assert.ok(long.part.text.length <= GROUP_LIMIT);
  assert.equal(guestArticle("q1", { message_text: "x" }).result.id.length, 32);
});

test("a guest route: the first desk reply goes to the guest chat, owner DM keeps the row; no buttons, ack answered", () => {
  const { store } = guestStore();
  store.enqueueAgentEntry(item({ text: "Пойдём в кино\n[[choices: Да | Нет]]", taskRef: "t_1" }), OWNER);
  const [row] = store.pendingOutbox();
  assert.equal(row.chat_id, OWNER);
  assert.equal(row.reply_to, null);
  assert.equal(row.markup, null);
  assert.deepEqual(JSON.parse(row.guest!), TARGET);
  // Later entries of the same task go to the DM, not to the guest chat again.
  store.enqueueAgentEntry(item({ entryId: "c_000011", text: "✅ **T**", taskRef: "t_1", consumesRoute: false }), OWNER);
  assert.equal(store.pendingOutbox().find((r) => r.turn_id === "c_000011")!.guest, null);

  const ack = guestStore();
  ack.store.enqueueAgentEntry(item({ text: "[[ack]]" }), OWNER);
  assert.equal(ack.store.pendingOutbox()[0].text, "👍 Записал");
});

test("guest delivery: short → one guest message; long → excerpt + full copy in DM; refused → DM copy", async () => {
  const short = guestStore();
  short.store.enqueueAgentEntry(item(), OWNER);
  const a = recorder();
  await deliver(short.store, a.send, short.store.pendingOutbox()[0], a.sendGuest);
  assert.deepEqual(a.guest, ["Ответ"]);
  assert.deepEqual(a.dm, []);

  const long = guestStore();
  long.store.enqueueAgentEntry(item({ text: "строка ответа\n".repeat(200) }), OWNER);
  const b = recorder();
  await deliver(long.store, b.send, long.store.pendingOutbox()[0], b.sendGuest);
  assert.equal(b.guest.length, 1);
  assert.ok(b.guest[0].endsWith(GUEST_MORE));
  assert.ok(b.dm[0].startsWith("Полный ответ для «Друзья»:"));

  const refused = guestStore();
  refused.store.enqueueAgentEntry(item(), OWNER);
  const c = recorder();
  await deliver(refused.store, c.send, refused.store.pendingOutbox()[0], async () => false);
  assert.match(c.dm[0], /^Не смог ответить в «Друзья»/);
});

test("guest delivery after a restart does not answer the guest chat twice", async () => {
  const path = tempDb();
  const first = guestStore(path);
  first.store.enqueueAgentEntry(item({ text: "строка ответа\n".repeat(200) }), OWNER);
  const row = first.store.pendingOutbox()[0];
  let guestCalls = 0;
  const failingDm = async () => { throw new Error("network down"); };
  await assert.rejects(deliver(first.store, failingDm, row, async () => (guestCalls++, true)));
  first.db.close();

  const second = openStore(path);
  const r = recorder();
  await deliver(second.store, r.send, second.store.pendingOutbox()[0], async (t, p) => (guestCalls++, r.sendGuest(t, p)));
  assert.equal(guestCalls, 1);
  assert.equal(r.dm.length, 1);
  assert.equal(second.store.pendingOutbox().length, 0);
});
