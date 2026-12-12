// One tick: every due reminder is sent once per (id, fire_at).
// The send key is stable for a firing, so a retry after a crash between
// "sent" and "recorded" is deduplicated by tg-send (--request-id) instead of repeated.

import { MAX_ATTEMPTS, type Reminder, type Store } from "./store.ts";

export type Sender = (key: string, text: string) => Promise<void>;
export type TickResult = { sent: number; failed: number; retrying: number };

export const fireKey = (reminder: Pick<Reminder, "id" | "next_at">) => `bb-remind:${reminder.id}:${reminder.next_at}`;
export const messageText = (reminder: Pick<Reminder, "text">) => `⏰ ${reminder.text}`;

export async function fireDue(store: Store, send: Sender, now: () => number = Date.now, warn: (text: string) => void = () => {}): Promise<TickResult> {
  const result: TickResult = { sent: 0, failed: 0, retrying: 0 };
  for (const reminder of store.due(now())) {
    const fire = store.claim(reminder, now());
    if (fire.status !== "pending") {
      store.skipSettled(reminder, fire, now());
      continue;
    }
    try {
      await send(fireKey(reminder), messageText(reminder));
    } catch (error) {
      const text = (error instanceof Error ? error.message : String(error)).slice(0, 300);
      const gaveUp = store.markAttemptFailed(reminder, text, now());
      warn(`reminder ${reminder.id}: send attempt ${fire.attempts + 1}/${MAX_ATTEMPTS} failed: ${text}`);
      if (gaveUp) result.failed++;
      else result.retrying++;
      continue;
    }
    store.markSent(reminder, now());
    result.sent++;
  }
  return result;
}
