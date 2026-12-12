// Sends one outbox row part by part. Each part gets a receipt before the next
// one goes out, so a restart mid-delivery continues instead of repeating.

import { ACTION_PROMPT, hasVisibleText, parts, render, stripQuietMarkers, type Part } from "./format.ts";
import { guestExcerpt, ownerCopy, type GuestTarget } from "./guest.ts";
import type { OutboxRow, Store } from "./store.ts";

export type SendPart = (chatId: number, part: Part, extra: Record<string, unknown>) => Promise<{ message_id: number }>;
/** Puts the answer into the guest chat; false when Telegram refused it for good (expired query). */
export type SendGuest = (target: GuestTarget, part: Part) => Promise<boolean>;

/** Receipt of the guest part: no message id exists, only whether it landed. */
const GUEST_OK = 0;
const GUEST_REFUSED = -1;

export async function deliver(store: Store, send: SendPart, row: OutboxRow, sendGuest?: SendGuest) {
  const clean = stripQuietMarkers(row.text);
  const empty = clean === "(пустой ответ)" || !hasVisibleText(render(clean)[0]);
  if (empty && !row.markup) {
    store.finishOutbox(row.id, "suppressed");
    return;
  }
  if (empty || clean !== row.text) row = { ...row, text: empty ? ACTION_PROMPT : clean };
  if (row.guest && sendGuest) return deliverGuest(store, send, row, JSON.parse(row.guest), sendGuest);
  const list = parts(row.text);
  const lastVisible = list.findLastIndex((part) => hasVisibleText(part.text));
  const sent = store.sentParts(row.id);
  for (let idx = 0; idx < list.length; idx++) {
    if (sent.has(idx) || !hasVisibleText(list[idx].text)) continue;
    const extra: Record<string, unknown> = {};
    if (idx === 0 && row.reply_to) extra.reply_parameters = { message_id: row.reply_to, allow_sending_without_reply: true };
    if (idx === lastVisible && row.markup) extra.reply_markup = JSON.parse(row.markup);
    const message = await send(row.chat_id, list[idx], extra);
    store.recordPart(row.id, idx, message.message_id);
  }
  store.finishOutbox(row.id, "sent");
}

/**
 * Guest Mode (bridge.py guest_legacy_plan): one message in the guest chat, cut to
 * GROUP_LIMIT; a cut answer, or one the guest chat refused, goes in full to the owner DM.
 */
async function deliverGuest(store: Store, send: SendPart, row: OutboxRow, target: GuestTarget, sendGuest: SendGuest) {
  const { part, shortened } = guestExcerpt(row.text);
  if (!store.sentParts(row.id).has(0)) {
    const landed = await sendGuest(target, part);
    store.recordPart(row.id, 0, landed ? GUEST_OK : GUEST_REFUSED);
  }
  const refused = store.guestRefused(row.id);
  if (shortened || refused) {
    const sent = store.sentParts(row.id);
    const copy = refused ? `Не смог ответить в «${target.title}» (вызов истёк):\n\n${row.text}` : ownerCopy(target.title, row.text);
    const list = parts(copy);
    for (let idx = 0; idx < list.length; idx++) {
      if (sent.has(idx + 1)) continue;
      const message = await send(row.chat_id, list[idx], { link_preview_options: { is_disabled: true } });
      store.recordPart(row.id, idx + 1, message.message_id);
    }
  }
  store.finishOutbox(row.id, "sent");
}
