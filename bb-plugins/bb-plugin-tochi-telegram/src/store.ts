// Everything durable lives in the plugin's own SQLite database.
// Outbox rows are UNIQUE(thread_id, turn_id); every sent part has a receipt,
// so a restart continues an interrupted delivery instead of repeating it.

import type { Incoming } from "./access.ts";
import { randomBytes } from "node:crypto";
import type Database from "better-sqlite3";
import { hasVisibleText, isAckOnly, parseMarker, stripQuietMarkers, visibleText } from "./format.ts";

export const MIGRATIONS = [
  `CREATE TABLE inbox (
    update_id INTEGER PRIMARY KEY, payload TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'new',
    attempts INTEGER NOT NULL DEFAULT 0, error TEXT, created_at INTEGER NOT NULL)`,
  `CREATE TABLE state (key TEXT PRIMARY KEY, value TEXT NOT NULL)`,
  `CREATE TABLE cursors (thread_id TEXT PRIMARY KEY, seq INTEGER NOT NULL)`,
  `CREATE TABLE routes (
    id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, chat_id INTEGER NOT NULL,
    message_id INTEGER, private INTEGER NOT NULL, created_at INTEGER NOT NULL, consumed INTEGER NOT NULL DEFAULT 0)`,
  `CREATE TABLE outbox (
    id INTEGER PRIMARY KEY AUTOINCREMENT, thread_id TEXT NOT NULL, turn_id TEXT NOT NULL,
    chat_id INTEGER NOT NULL, reply_to INTEGER, text TEXT NOT NULL, markup TEXT,
    status TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0, error TEXT,
    created_at INTEGER NOT NULL, UNIQUE(thread_id, turn_id))`,
  `CREATE TABLE outbox_parts (
    outbox_id INTEGER NOT NULL, idx INTEGER NOT NULL, message_id INTEGER NOT NULL, PRIMARY KEY (outbox_id, idx))`,
  `CREATE TABLE cards (
    interaction_id TEXT PRIMARY KEY, thread_id TEXT NOT NULL, payload TEXT NOT NULL,
    chat_id INTEGER, message_id INTEGER, status TEXT NOT NULL DEFAULT 'new',
    answers TEXT NOT NULL DEFAULT '{}', created_at INTEGER NOT NULL)`,
  `CREATE TABLE tokens (
    token TEXT PRIMARY KEY, kind TEXT NOT NULL, ref TEXT NOT NULL, value TEXT NOT NULL,
    label TEXT NOT NULL, chat_id INTEGER NOT NULL, expires_at INTEGER, used_at INTEGER)`,
  // Guest Mode: the answer goes to a chat the bot is not in (JSON GuestTarget).
  `ALTER TABLE routes ADD COLUMN guest TEXT`,
  `ALTER TABLE outbox ADD COLUMN guest TEXT`,
];

export const CHOICE_TTL_MS = 30 * 60 * 1000;
export const CHOSEN = "x"; // callback_data of the "✅ choice" button: pressing it does nothing

export type OutboxRow = {
  id: number; thread_id: string; turn_id: string; chat_id: number; reply_to: number | null;
  text: string; markup: string | null; status: string; attempts: number;
  /** Guest Mode target (JSON GuestTarget): chat_id is then the owner, for the full copy. */
  guest?: string | null;
};
export type TokenRow = {
  token: string; kind: string; ref: string; value: string; label: string;
  chat_id: number; expires_at: number | null; used_at: number | null;
};
export type CardRow = {
  interaction_id: string; thread_id: string; payload: string; chat_id: number | null;
  message_id: number | null; status: string; answers: string;
};
export type TurnResult = {
  threadId: string;
  turnId: string;
  seq: number;
  completedAt: number;
  text: string;
  /** Answers in the assistant thread go back to the chat that asked. */
  routed: boolean;
};

/** Agent mode: one chat entry to deliver. `key` is the pseudo thread id ("agent:<slug>"). */
export type AgentEntryItem = {
  key: string;
  entryId: string;
  /** Entry time, ms. */
  at: number;
  text: string;
  taskRef: string | null;
  consumesRoute: boolean;
};

export const newToken = () => randomBytes(6).toString("hex");
export const callbackData = (token: string) => `t:${token}`;

export function createStore(db: Database.Database, now: () => number = Date.now) {
  const get = (key: string): string | null =>
    (db.prepare("SELECT value FROM state WHERE key = ?").get(key) as { value: string } | undefined)?.value ?? null;
  const set = (key: string, value: string) =>
    db.prepare("INSERT INTO state (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value").run(key, value);

  function addToken(kind: string, ref: string, value: string, label: string, chatId: number, ttlMs: number | null): string {
    const token = newToken();
    db.prepare("INSERT INTO tokens (token, kind, ref, value, label, chat_id, expires_at) VALUES (?, ?, ?, ?, ?, ?, ?)")
      .run(token, kind, ref, value, label, chatId, ttlMs === null ? null : now() + ttlMs);
    return token;
  }

  type Route = { chat_id: number; message_id: number | null; private: number; guest?: string | null };

  /** Marks every open route of a thread up to `at` answered; returns the latest one. */
  function consumeRoute(threadId: string, at: number): Route | undefined {
    const route = db.prepare(
      `SELECT * FROM routes WHERE thread_id = ? AND consumed = 0 AND created_at <= ? ORDER BY id DESC LIMIT 1`,
    ).get(threadId, at) as Route | undefined;
    if (route) db.prepare("UPDATE routes SET consumed = 1 WHERE thread_id = ? AND consumed = 0 AND created_at <= ?").run(threadId, at);
    return route;
  }

  const hasOutbox = (threadId: string, turnId: string) =>
    !!db.prepare("SELECT 1 FROM outbox WHERE thread_id = ? AND turn_id = ?").get(threadId, turnId);

  /** Persist suppressed answers too, so catch-up advances without resending them. */
  function insertOutbox(threadId: string, turnId: string, route: Route | undefined, ownerId: number, source: string) {
    const guest = route?.guest ?? null;
    const chatId = guest ? ownerId : route?.chat_id ?? ownerId;
    const isPrivate = route ? route.private === 1 : true;
    const replyTo = route && !isPrivate && !guest ? route.message_id : null;
    const [clean, spec] = parseMarker(stripQuietMarkers(source).trim());
    // The guest call already shows "⏳ Работаю…"; a deliberate ack closes that status.
    const text = guest && isAckOnly(source) ? "👍 Записал" : visibleText(clean, spec, isPrivate);
    const status = hasVisibleText(text) ? "pending" : "suppressed";
    const markup = status === "pending" && spec && isPrivate
      ? JSON.stringify({ inline_keyboard: markerKeyboard(spec, threadId, chatId) }) : null;
    db.prepare(
      `INSERT INTO outbox (thread_id, turn_id, chat_id, reply_to, text, markup, status, created_at, guest)
       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)`,
    ).run(threadId, turnId, chatId, replyTo, text, markup, status, now(), guest);
  }

  /** Records one finished turn for delivery and advances the thread cursor, atomically. */
  const enqueueTurn = db.transaction((turn: TurnResult, ownerId: number) => {
    const route = turn.routed ? consumeRoute(turn.threadId, turn.completedAt) : undefined;
    if (!hasOutbox(turn.threadId, turn.turnId)) insertOutbox(turn.threadId, turn.turnId, route, ownerId, turn.text);
    setCursor(turn.threadId, turn.seq);
  });

  /**
   * Agent mode: one chat entry for delivery, keyed by its id. A front-desk reply
   * answers the latest open inbound message (its chat); later entries about the
   * same task (desk replies, result cards) go to that chat too.
   */
  const enqueueAgentEntry = db.transaction((entry: AgentEntryItem, ownerId: number) => {
    if (hasOutbox(entry.key, entry.entryId)) return;
    const taskKey = entry.taskRef ? `taskroute:${entry.key}:${entry.taskRef}` : null;
    const saved = taskKey ? get(taskKey) : null;
    let route: Route | undefined = saved ? JSON.parse(saved) : undefined;
    if (!route && entry.consumesRoute) {
      route = consumeRoute(entry.key, entry.at);
      // A guest chat takes one answer: later entries of the task go to the owner DM.
      if (route && taskKey && !route.guest) set(taskKey, JSON.stringify({ chat_id: route.chat_id, message_id: route.message_id, private: route.private }));
    }
    insertOutbox(entry.key, entry.entryId, route, ownerId, entry.text);
  });

  function markerKeyboard(spec: NonNullable<ReturnType<typeof parseMarker>[1]>, threadId: string, chatId: number) {
    if (spec.kind === "choices") {
      return spec.options.map((option) => [
        { text: option, callback_data: callbackData(addToken("choice", threadId, option, option, chatId, CHOICE_TTL_MS)) },
      ]);
    }
    return [[
      { text: "✅ Да", callback_data: callbackData(addToken("confirm", threadId, "yes", spec.action, chatId, CHOICE_TTL_MS)) },
      { text: "❌ Нет", callback_data: callbackData(addToken("confirm", threadId, "no", spec.action, chatId, CHOICE_TTL_MS)) },
    ]];
  }

  function cursor(threadId: string): number | null {
    return (db.prepare("SELECT seq FROM cursors WHERE thread_id = ?").get(threadId) as { seq: number } | undefined)?.seq ?? null;
  }
  function setCursor(threadId: string, seq: number) {
    db.prepare(
      "INSERT INTO cursors (thread_id, seq) VALUES (?, ?) ON CONFLICT(thread_id) DO UPDATE SET seq = MAX(seq, excluded.seq)",
    ).run(threadId, seq);
  }

  return {
    get,
    set,
    cursor,
    setCursor,
    enqueueTurn: (turn: TurnResult, ownerId: number) => enqueueTurn(turn, ownerId),
    enqueueAgentEntry: (entry: AgentEntryItem, ownerId: number) => enqueueAgentEntry(entry, ownerId),
    /** The outbox key (agent chat entry id) of a message we sent, for replies to it. */
    turnOfMessage(threadId: string, chatId: number, messageId: number): string | null {
      const row = db.prepare(
        `SELECT o.turn_id FROM outbox o JOIN outbox_parts p ON p.outbox_id = o.id
         WHERE o.thread_id = ? AND o.chat_id = ? AND p.message_id = ?`,
      ).get(threadId, chatId, messageId) as { turn_id: string } | undefined;
      return row?.turn_id ?? null;
    },
    addToken,

    addRoute(threadId: string, chatId: number, messageId: number | null, isPrivate: boolean, guest: string | null = null): number {
      return Number(db.prepare("INSERT INTO routes (thread_id, chat_id, message_id, private, created_at, guest) VALUES (?, ?, ?, ?, ?, ?)")
        .run(threadId, chatId, messageId, isPrivate ? 1 : 0, now(), guest).lastInsertRowid);
    },
    dropRoute(id: number) {
      db.prepare("DELETE FROM routes WHERE id = ?").run(id);
    },

    enqueueText(chatId: number, text: string, key = `manual:${newToken()}`) {
      db.prepare("INSERT OR IGNORE INTO outbox (thread_id, turn_id, chat_id, text, created_at) VALUES ('-', ?, ?, ?, ?)")
        .run(key, chatId, text, now());
    },
    pendingOutbox(): OutboxRow[] {
      return db.prepare("SELECT * FROM outbox WHERE status = 'pending' ORDER BY id LIMIT 50").all() as OutboxRow[];
    },
    sentParts(outboxId: number): Set<number> {
      const rows = db.prepare("SELECT idx FROM outbox_parts WHERE outbox_id = ?").all(outboxId) as { idx: number }[];
      return new Set(rows.map((row) => row.idx));
    },
    /** The guest chat refused the answer (receipt -1 on part 0). */
    guestRefused(outboxId: number): boolean {
      const row = db.prepare("SELECT message_id FROM outbox_parts WHERE outbox_id = ? AND idx = 0").get(outboxId) as { message_id: number } | undefined;
      return row?.message_id === -1;
    },
    recordPart(outboxId: number, idx: number, messageId: number) {
      db.prepare("INSERT OR IGNORE INTO outbox_parts (outbox_id, idx, message_id) VALUES (?, ?, ?)").run(outboxId, idx, messageId);
    },
    finishOutbox(id: number, status: "sent" | "failed" | "suppressed", error: string | null = null) {
      db.prepare("UPDATE outbox SET status = ?, error = ?, attempts = attempts + 1 WHERE id = ?").run(status, error, id);
    },
    failOutboxAttempt(id: number, error: string, maxAttempts = 5) {
      db.prepare(
        "UPDATE outbox SET attempts = attempts + 1, error = ?, status = CASE WHEN attempts + 1 >= ? THEN 'failed' ELSE status END WHERE id = ?",
      ).run(error, maxAttempts, id);
    },

    /** Stores updates and advances the offset in one transaction: nothing is acknowledged before it is saved. */
    saveUpdates: db.transaction((updates: Incoming[], accept: (update: Incoming) => boolean = () => true) => {
      let offset = Number(get("offset") ?? 0);
      for (const update of updates) {
        if (accept(update)) db.prepare("INSERT OR IGNORE INTO inbox (update_id, payload, created_at) VALUES (?, ?, ?)")
          .run(update.update_id, JSON.stringify(update), now());
        offset = Math.max(offset, update.update_id + 1);
      }
      set("offset", String(offset));
    }),
    offset: () => Number(get("offset") ?? 0),
    pendingInbox(): { update_id: number; payload: string; attempts: number }[] {
      return db.prepare("SELECT update_id, payload, attempts FROM inbox WHERE status = 'new' ORDER BY update_id LIMIT 20").all() as any[];
    },
    finishInbox(updateId: number, status: "done" | "ignored" | "error", error: string | null = null) {
      db.prepare("UPDATE inbox SET status = ?, error = ? WHERE update_id = ?").run(status, error, updateId);
    },
    retryInbox(updateId: number, error: string) {
      db.prepare("UPDATE inbox SET attempts = attempts + 1, error = ? WHERE update_id = ?").run(error, updateId);
    },

    token(token: string): TokenRow | undefined {
      return db.prepare("SELECT * FROM tokens WHERE token = ?").get(token) as TokenRow | undefined;
    },
    /** Single-use claim; returns why it failed, or null when this caller now owns the press. */
    claimToken(token: string, chatId: number): "missing" | "expired" | "used" | null {
      const row = db.prepare("SELECT * FROM tokens WHERE token = ? AND chat_id = ?").get(token, chatId) as TokenRow | undefined;
      if (!row) return "missing";
      if (row.used_at !== null) return "used";
      if (row.expires_at !== null && row.expires_at < now()) return "expired";
      const claimed = db.prepare("UPDATE tokens SET used_at = ? WHERE token = ? AND used_at IS NULL").run(now(), token).changes;
      return claimed ? null : "used";
    },
    unclaimToken(token: string) {
      db.prepare("UPDATE tokens SET used_at = NULL WHERE token = ?").run(token);
    },
    /** A pressed choice disables its siblings on the same keyboard. */
    useSiblings(tokens: string[]) {
      const stmt = db.prepare("UPDATE tokens SET used_at = COALESCE(used_at, ?) WHERE token = ?");
      for (const token of tokens) stmt.run(now(), token);
    },

    card(interactionId: string): CardRow | undefined {
      return db.prepare("SELECT * FROM cards WHERE interaction_id = ?").get(interactionId) as CardRow | undefined;
    },
    cardByMessage(chatId: number, messageId: number): CardRow | undefined {
      return db.prepare("SELECT * FROM cards WHERE chat_id = ? AND message_id = ?").get(chatId, messageId) as CardRow | undefined;
    },
    /** True when this call created the card (the caller then sends it). */
    addCard(interactionId: string, threadId: string, payload: unknown): boolean {
      return db.prepare("INSERT OR IGNORE INTO cards (interaction_id, thread_id, payload, created_at) VALUES (?, ?, ?, ?)")
        .run(interactionId, threadId, JSON.stringify(payload), now()).changes === 1;
    },
    cardSent(interactionId: string, chatId: number, messageId: number) {
      db.prepare("UPDATE cards SET chat_id = ?, message_id = ?, status = 'sent' WHERE interaction_id = ?").run(chatId, messageId, interactionId);
    },
    setCardStatus(interactionId: string, status: string) {
      db.prepare("UPDATE cards SET status = ? WHERE interaction_id = ?").run(status, interactionId);
    },
    setCardAnswers(interactionId: string, answers: unknown) {
      db.prepare("UPDATE cards SET answers = ? WHERE interaction_id = ?").run(JSON.stringify(answers), interactionId);
    },

    counts() {
      const count = (sql: string) => (db.prepare(sql).get() as { n: number }).n;
      return {
        outboxPending: count("SELECT COUNT(*) AS n FROM outbox WHERE status = 'pending'"),
        outboxFailed: count("SELECT COUNT(*) AS n FROM outbox WHERE status = 'failed'"),
        inboxPending: count("SELECT COUNT(*) AS n FROM inbox WHERE status = 'new'"),
        cardsOpen: count("SELECT COUNT(*) AS n FROM cards WHERE status IN ('new', 'sent')"),
      };
    },
  };
}

export type Store = ReturnType<typeof createStore>;
