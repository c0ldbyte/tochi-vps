// Reminders and their firings in the plugin's SQLite.
// fired is keyed (reminder_id, fire_at): one firing is claimed once, and once it
// is 'sent' it is never sent again, also across a plugin restart.

import type Database from "better-sqlite3";
import { nextCron, type Plan } from "./schedule.ts";

export const MIGRATIONS = [
  `CREATE TABLE reminders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL, kind TEXT NOT NULL, spec TEXT NOT NULL,
    tz TEXT NOT NULL, next_at INTEGER, status TEXT NOT NULL DEFAULT 'active', last_error TEXT,
    source TEXT NOT NULL, created_at INTEGER NOT NULL)`,
  `CREATE INDEX reminders_due ON reminders (status, next_at)`,
  `CREATE TABLE fired (
    reminder_id INTEGER NOT NULL, fire_at INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
    attempts INTEGER NOT NULL DEFAULT 0, error TEXT, updated_at INTEGER NOT NULL,
    PRIMARY KEY (reminder_id, fire_at))`,
];

export const MAX_ATTEMPTS = 3;

export type Reminder = {
  id: number; text: string; kind: "once" | "cron"; spec: string; tz: string; next_at: number | null;
  status: "active" | "done" | "failed" | "cancelled"; last_error: string | null; source: string; created_at: number;
};
export type Fired = { reminder_id: number; fire_at: number; status: "pending" | "sent" | "failed"; attempts: number; error: string | null };
export type ListedReminder = Reminder & { sent: number };

export function createStore(db: Database.Database) {
  const get = (id: number) => db.prepare("SELECT * FROM reminders WHERE id = ?").get(id) as Reminder | undefined;
  const fired = (id: number, fireAt: number) =>
    db.prepare("SELECT * FROM fired WHERE reminder_id = ? AND fire_at = ?").get(id, fireAt) as Fired | undefined;

  /** Once → done; cron → next time after the firing (and after now, so a long outage gives one catch-up, not a flood). */
  function advance(reminder: Reminder, now: number, error: string | null) {
    if (reminder.kind === "once") {
      db.prepare("UPDATE reminders SET status = ?, next_at = NULL, last_error = ? WHERE id = ? AND status = 'active'")
        .run(error ? "failed" : "done", error, reminder.id);
      return;
    }
    const next = nextCron(reminder.spec, reminder.tz, Math.max(reminder.next_at ?? now, now));
    db.prepare("UPDATE reminders SET next_at = ?, last_error = ? WHERE id = ? AND status = 'active'").run(next, error, reminder.id);
  }

  return {
    get,
    fired,

    add(text: string, plan: Plan, source: string, now: number): number {
      return Number(db.prepare(
        "INSERT INTO reminders (text, kind, spec, tz, next_at, source, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
      ).run(text, plan.kind, plan.spec, plan.tz, plan.nextAt, source, now).lastInsertRowid);
    },

    /** Active and failed by default; `all` adds done and cancelled. `sent` counts delivered firings. */
    list(all = false): ListedReminder[] {
      const where = all ? "" : "WHERE r.status IN ('active', 'failed')";
      return db.prepare(
        `SELECT r.*, (SELECT COUNT(*) FROM fired f WHERE f.reminder_id = r.id AND f.status = 'sent') AS sent
         FROM reminders r ${where} ORDER BY r.status = 'active' DESC, r.next_at, r.id`,
      ).all() as ListedReminder[];
    },

    cancel(id: number): boolean {
      return db.prepare("UPDATE reminders SET status = 'cancelled', next_at = NULL WHERE id = ? AND status = 'active'").run(id).changes === 1;
    },

    due(now: number): Reminder[] {
      return db.prepare("SELECT * FROM reminders WHERE status = 'active' AND next_at <= ? ORDER BY next_at, id LIMIT 50").all(now) as Reminder[];
    },

    /** Claims the firing (reminder_id, fire_at); returns its row, existing or new. */
    claim(reminder: Reminder, now: number): Fired {
      db.prepare("INSERT OR IGNORE INTO fired (reminder_id, fire_at, updated_at) VALUES (?, ?, ?)").run(reminder.id, reminder.next_at, now);
      return fired(reminder.id, reminder.next_at!)!;
    },

    /** Firing delivered: record it and move the reminder on, atomically. */
    markSent: db.transaction((reminder: Reminder, now: number) => {
      db.prepare("UPDATE fired SET status = 'sent', error = NULL, attempts = attempts + 1, updated_at = ? WHERE reminder_id = ? AND fire_at = ?")
        .run(now, reminder.id, reminder.next_at);
      advance(reminder, now, null);
    }),

    /** A firing already recorded as sent or failed (crash before advance): only move the reminder on. */
    skipSettled: db.transaction((reminder: Reminder, fire: Fired, now: number) => {
      advance(reminder, now, fire.status === "failed" ? fire.error : null);
    }),

    /** One failed attempt; after MAX_ATTEMPTS the firing is failed (once → reminder failed, cron → next time). */
    markAttemptFailed: db.transaction((reminder: Reminder, error: string, now: number): boolean => {
      db.prepare("UPDATE fired SET attempts = attempts + 1, error = ?, updated_at = ? WHERE reminder_id = ? AND fire_at = ?")
        .run(error, now, reminder.id, reminder.next_at);
      const row = fired(reminder.id, reminder.next_at!)!;
      if (row.attempts < MAX_ATTEMPTS) return false;
      db.prepare("UPDATE fired SET status = 'failed' WHERE reminder_id = ? AND fire_at = ?").run(reminder.id, reminder.next_at);
      advance(reminder, now, `${new Date(reminder.next_at!).toISOString()}: ${error}`);
      return true;
    }),
  };
}

export type Store = ReturnType<typeof createStore>;
