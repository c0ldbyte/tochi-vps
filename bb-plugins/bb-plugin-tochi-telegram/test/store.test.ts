import assert from "node:assert/strict";
import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import Database from "better-sqlite3";
import { deliver } from "../src/outbox.ts";
import { CHOICE_TTL_MS, MIGRATIONS, createStore, type TurnResult } from "../src/store.ts";

const OWNER = 111;

/** Opens the same file each time: a new handle + store stands in for a plugin restart. */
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
const tempDb = () => join(mkdtempSync(join(tmpdir(), "tochi-")), "data.db");
const turn = (extra: Partial<TurnResult> = {}): TurnResult =>
  ({ threadId: "th-a", turnId: "turn-1", seq: 10, completedAt: Date.now(), text: "Готово", routed: false, ...extra });

test("same thread+turn twice → one send, also across a restart", async () => {
  const path = tempDb();
  let first = openStore(path);
  first.store.enqueueTurn(turn(), OWNER);
  first.db.close();

  const second = openStore(path);
  second.store.enqueueTurn(turn(), OWNER);
  const sends: string[] = [];
  for (const row of second.store.pendingOutbox()) {
    await deliver(second.store, async (_chat, part) => (sends.push(part.text), { message_id: sends.length }), row);
  }
  second.store.enqueueTurn(turn(), OWNER); // a late duplicate event after delivery
  assert.equal(second.store.pendingOutbox().length, 0);
  assert.deepEqual(sends, ["Готово"]);
  assert.equal(second.store.cursor("th-a"), 10);
});

test("a restart mid-send continues with the missing parts only", async () => {
  const path = tempDb();
  const long = Array.from({ length: 3 }, (_, i) => `${i}`.repeat(3000)).join("\n");
  let { db, store } = openStore(path);
  store.enqueueTurn(turn({ text: long }), OWNER);
  const sends: string[] = [];
  let calls = 0;
  const flaky = async (_chat: number, part: { text: string }) => {
    if (++calls === 2) throw new Error("network down");
    sends.push(part.text[0]);
    return { message_id: calls };
  };
  await assert.rejects(deliver(store, flaky, store.pendingOutbox()[0]));
  db.close();

  ({ db, store } = openStore(path));
  const row = store.pendingOutbox()[0];
  await deliver(store, async (_chat, part) => (sends.push(part.text[0]), { message_id: 99 }), row);
  assert.deepEqual(sends, ["0", "1", "2"]);
  assert.equal(store.pendingOutbox().length, 0);
});

test("[[ack]] answers are suppressed, not sent", () => {
  const { store } = openStore(tempDb());
  store.enqueueTurn(turn({ text: "[[ack:seen]]" }), OWNER);
  assert.equal(store.pendingOutbox().length, 0);
  assert.equal(store.cursor("th-a"), 10);
});

test("only actionable replies reach the mock transport, with text and buttons together", async () => {
  const { store } = openStore(":memory:");
  const ignored = [" \t", "\u200b", "[[ack]]", "[[silent]]", "[[ack:seen]]\n[[silent]]",
    "[[confirm]]", "[[choices: | ]]", "```\n```"];
  ignored.forEach((text, index) => store.enqueueTurn(turn({ turnId: `ignored-${index}`, text }), OWNER));
  store.enqueueText(OWNER, "(пустой ответ)", "old-empty");
  store.enqueueTurn(turn({ turnId: "choices", text: "[[choices: Утром | Вечером]]" }), OWNER);
  store.enqueueTurn(turn({ turnId: "confirm", text: "[[confirm: перенести встречу]]" }), OWNER);
  const sends: { text: string; extra: Record<string, unknown> }[] = [];
  for (const row of store.pendingOutbox()) {
    await deliver(store, async (_chat, part, extra) => {
      sends.push({ text: part.text, extra });
      return { message_id: sends.length };
    }, row);
  }
  assert.deepEqual(sends.map(({ text }) => text), [
    "Выбери вариант кнопкой ниже.",
    "Подтвердить: перенести встречу\n\nНажми «Да» или «Нет».",
  ]);
  assert.ok(sends.every(({ extra }) => !!extra.reply_markup));
  assert.equal(store.pendingOutbox().length, 0);
});

test("answers route to the asking chat; routines go to the owner DM", () => {
  let clock = 1_000;
  const { store } = openStore(tempDb(), () => clock);
  store.addRoute("assistant", -100, 55, false);
  clock = 2_000;
  store.enqueueTurn(turn({ threadId: "assistant", turnId: "t1", completedAt: 3_000, routed: true }), OWNER);
  store.enqueueTurn(turn({ threadId: "assistant", turnId: "t2", seq: 11, completedAt: 4_000, routed: true }), OWNER);
  store.enqueueTurn(turn({ threadId: "routine", turnId: "r1", routed: false }), OWNER);
  const rows = store.pendingOutbox();
  assert.deepEqual(rows.map((r) => [r.turn_id, r.chat_id, r.reply_to]), [["t1", -100, 55], ["t2", OWNER, null], ["r1", OWNER, null]]);
});

test("choices markers become single-use buttons with 30 min TTL; groups get none", () => {
  let clock = 1_000;
  const { store } = openStore(tempDb(), () => clock);
  store.enqueueTurn(turn({ text: "Как?\n[[choices: Быстро | Надёжно]]" }), OWNER);
  const [row] = store.pendingOutbox();
  assert.equal(row.text, "Как?");
  const keyboard = JSON.parse(row.markup!).inline_keyboard;
  assert.deepEqual(keyboard.map((r: any) => r[0].text), ["Быстро", "Надёжно"]);
  const data: string = keyboard[0][0].callback_data;
  assert.ok(Buffer.byteLength(data) <= 64);
  const token = data.slice(2);
  assert.equal(store.token(token)!.value, "Быстро");
  assert.equal(store.token(token)!.ref, "th-a");
  assert.equal(store.claimToken(token, 999), "missing"); // another chat
  assert.equal(store.claimToken(token, OWNER), null);
  assert.equal(store.claimToken(token, OWNER), "used");

  const other = keyboard[1][0].callback_data.slice(2);
  clock += CHOICE_TTL_MS + 1;
  assert.equal(store.claimToken(other, OWNER), "expired");

  store.addRoute("assistant", -100, 7, false);
  store.enqueueTurn(turn({ threadId: "assistant", turnId: "g", text: "Ок\n[[choices: A | B]]", completedAt: clock + 1, routed: true }), OWNER);
  const groupRow = store.pendingOutbox().find((r) => r.turn_id === "g")!;
  assert.equal(groupRow.markup, null);
  assert.equal(groupRow.text, "Ок\n\nВарианты: A / B");
});

test("confirm marker gets Да/Нет buttons", () => {
  const { store } = openStore(tempDb());
  store.enqueueTurn(turn({ text: "Готов.\n[[confirm: запушить ветку]]" }), OWNER);
  const [row] = store.pendingOutbox();
  const buttons = JSON.parse(row.markup!).inline_keyboard[0];
  assert.deepEqual(buttons.map((b: any) => b.text), ["✅ Да", "❌ Нет"]);
  const yes = store.token(buttons[0].callback_data.slice(2))!;
  assert.deepEqual([yes.kind, yes.value, yes.label], ["confirm", "yes", "запушить ветку"]);
});

test("updates are stored before the offset moves, and duplicates are ignored", () => {
  const { store } = openStore(tempDb());
  store.saveUpdates([{ update_id: 5 }, { update_id: 6 }]);
  store.saveUpdates([{ update_id: 6 }]);
  assert.equal(store.offset(), 7);
  assert.deepEqual(store.pendingInbox().map((r) => r.update_id), [5, 6]);
});
