import assert from "node:assert/strict";
import { test } from "node:test";
import Database from "better-sqlite3";
import { acceptUpdate, allowDelivery, parseOwnerId, type Incoming } from "../src/access.ts";
import { createStore, MIGRATIONS } from "../src/store.ts";

const OWNER = 111;
const OTHER = 222;
const direct = { botUsername: "demo_bot", allowGroups: false, allowGuests: false };
const shared = { ...direct, allowGroups: true, allowGuests: true };
const dm = (sender = OWNER, chatId = sender) => ({
  message_id: 1, from: { id: sender }, chat: { id: chatId, type: "private" }, text: "Hi",
});

test("only positive decimal Telegram user IDs are accepted", () => {
  assert.equal(parseOwnerId(String(OWNER)), OWNER);
  for (const invalid of ["", "0", "0x10", "1.1", "-500", "@person", "1e3", "9".repeat(30)]) {
    assert.throws(() => parseOwnerId(invalid), /owner_id/);
  }
});

test("buttons only work for the owner in their own DM", () => {
  const callback = (sender: number, chat: number): Incoming => ({
    update_id: 1, callback_query: { from: { id: sender }, message: dm(OTHER, chat) },
  });
  assert.equal(acceptUpdate(callback(OWNER, OWNER), OWNER, direct), true);
  assert.equal(acceptUpdate(callback(OTHER, OWNER), OWNER, shared), false);
  assert.equal(acceptUpdate(callback(OWNER, OTHER), OWNER, shared), false);
  assert.equal(acceptUpdate({ update_id: 1, callback_query: { from: { id: OWNER } } }, OWNER, shared), false);
});

test("guests and groups require opt-in and a call from the owner", () => {
  const group = (sender: number) => ({
    ...dm(sender), chat: { id: -123, type: "group" }, text: "@demo_bot hi",
    entities: [{ type: "mention", offset: 0, length: 9 }],
  });
  for (const sender of [OWNER, OTHER]) {
    const guest = { ...group(sender), guest_query_id: "q", guest_bot_caller_user: { id: sender } };
    const updates = [{ update_id: 1, message: group(sender) }, { update_id: 2, guest_message: guest }];
    for (const update of updates) {
      assert.equal(acceptUpdate(update, OWNER, direct), false);
      assert.equal(acceptUpdate(update, OWNER, shared), sender === OWNER);
    }
  }
});

test("skipped updates advance the cursor without retaining other users' messages", () => {
  const db = new Database(":memory:");
  try {
    MIGRATIONS.forEach((sql) => db.exec(sql));
    const store = createStore(db);
    store.saveUpdates([
      { update_id: 1, message: dm() },
      { update_id: 2, message: dm(OTHER) },
      { update_id: 3, message: dm(OWNER, OTHER) },
    ], (update) => acceptUpdate(update, OWNER, direct));
    assert.deepEqual(store.pendingInbox().map((r) => r.update_id), [1]);
    assert.equal(store.offset(), 4);
  } finally {
    db.close();
  }
});

test("after disabling shared chats, queued messages can only go to the current owner", () => {
  for (const row of [{ chat_id: -123 }, { chat_id: OWNER, guest: "{}" }]) {
    assert.equal(allowDelivery(row, OWNER, direct), false);
    assert.equal(allowDelivery(row, OWNER, shared), true);
  }
  assert.equal(allowDelivery({ chat_id: OWNER }, OWNER, direct), true);
  assert.equal(allowDelivery({ chat_id: OTHER }, OWNER, shared), false);
});
