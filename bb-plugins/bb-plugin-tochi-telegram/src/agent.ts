// Agent mode: Telegram talks to an Agents-plugin agent (its chat) instead of one thread.
// Pure helpers only; the RPC calls live in server.ts.
//
// Chat entries (agents plugin, lib/types.ts): user | agent | task | notice | relay.
// Ids are "c_000123", increasing. What goes to Telegram:
// - agent: front-desk replies, unless it answers another agent;
// - task: result / review / failed / needs_you cards meant for the user;
// - notice: errors only.
// A result card whose desk reply is still being written (compact "pending") waits:
// if the reply carries its content the card folds to a line ("on") and is skipped.

import { createHash } from "node:crypto";

export const PENDING_CARD_MAX_MS = 10 * 60 * 1000;

const TASK_ICONS: Record<string, string> = { result: "✅", review: "👀", failed: "❌", needs_you: "❓" };

export type ChatEntry = { id: string; ts: string; kind: string; [key: string]: any };

export type Decision =
  | { action: "send"; text: string; taskRef: string | null; consumesRoute: boolean }
  | { action: "skip" }
  | { action: "wait" };

/** chat.send wants `ck_` + 16 of [a-z0-9]; the same seed always gives the same key (idempotent send). */
export const clientKey = (seed: string) => "ck_" + createHash("sha256").update(seed).digest("hex").slice(0, 16);

export function entryNumber(id: string | undefined): number | null {
  const match = /^c_(\d+)$/.exec(id ?? "");
  return match ? Number(match[1]) : null;
}

/** The front-desk thread of an agent entry: its eventKey is "<threadId>:<turn>:agent". */
export function deskThreadOf(entry: ChatEntry): string | null {
  if (entry.kind !== "agent") return null;
  return /^(thr_[A-Za-z0-9]+):/.exec(String(entry.eventKey ?? ""))?.[1] ?? null;
}

export function decideEntry(entry: ChatEntry, now: number): Decision {
  if (entry.kind === "agent") {
    const text = String(entry.text ?? "").trim();
    if (!text || entry.answers) return { action: "skip" };
    return { action: "send", text, taskRef: entry.about ?? null, consumesRoute: true };
  }
  if (entry.kind === "task") {
    const icon = TASK_ICONS[entry.event];
    if (!icon || entry.returnedTo || entry.askedOf || entry.askedBy === "agent") return { action: "skip" };
    if (entry.event === "needs_you" && entry.cardId) return { action: "skip" }; // the interaction card covers it
    if (entry.compact === "on") return { action: "skip" };
    if (entry.compact === "pending" && now - Date.parse(entry.ts) < PENDING_CARD_MAX_MS) return { action: "wait" };
    const body = String(entry.text ?? "").trim();
    const text = `${icon} **${entry.title || "задача"}**${body ? `\n\n${body}` : ""}`;
    return { action: "send", text, taskRef: entry.task ?? null, consumesRoute: false };
  }
  if (entry.kind === "notice" && entry.level === "error" && String(entry.text ?? "").trim()) {
    return { action: "send", text: `⚠️ ${entry.text}`, taskRef: null, consumesRoute: false };
  }
  return { action: "skip" }; // user messages (ours included), relays, info notices
}

export type Planned = { entry: ChatEntry; text: string; taskRef: string | null; consumesRoute: boolean };

/**
 * One page of chat.list after the cursor. The durable cursor stops before the
 * first waiting card, so it is read again next time; later entries still go out
 * (the outbox is keyed by entry id, a repeat is a no-op).
 */
export function planPage(entries: ChatEntry[], cursor: number, now: number) {
  const sends: Planned[] = [];
  let next = cursor;
  let blocked = false;
  for (const entry of entries) {
    const n = entryNumber(entry.id);
    if (n === null || n <= cursor) continue;
    const decision = decideEntry(entry, now);
    if (decision.action === "wait") blocked = true;
    if (decision.action === "send") sends.push({ entry, text: decision.text, taskRef: decision.taskRef, consumesRoute: decision.consumesRoute });
    if (!blocked) next = n;
  }
  return { sends, cursor: next, blocked };
}

export function mimeType(name: string, kind: "image" | "file" | "voice", given?: string): string | null {
  if (given) return given;
  if (kind === "image") return "image/jpeg";
  if (kind === "voice") return "audio/ogg";
  return null;
}
