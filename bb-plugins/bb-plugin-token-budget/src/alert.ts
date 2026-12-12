// The daily warning: sent at most once per day, also across plugin restarts.

import type { Store } from "./store.ts";
import { alertText } from "./report.ts";

export type AlertResult = "under" | "already" | "sent";

export async function checkAlert(store: Store, day: string, limit: number, send: (text: string) => Promise<void>): Promise<AlertResult> {
  const agents = store.agents([day]);
  const total = agents.reduce((n, a) => n + a.billable, 0);
  if (total <= limit) return "under";
  // Claimed synchronously before the await: a parallel tick sees the claim and stops.
  if (!store.claimAlert(day, total)) return "already";
  try {
    await send(alertText(day, total, limit, agents));
  } catch (error) {
    store.releaseAlert(day);
    throw error;
  }
  store.markAlertSent(day);
  return "sent";
}
