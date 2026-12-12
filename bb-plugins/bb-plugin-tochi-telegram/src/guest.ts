// Telegram Guest Mode (Bot API 10.0): the owner calls the bot in a chat it is not in.
// Port of tg-chief/bridge.py (handle_guest, start_guest_reply, guest_legacy_plan)
// and tglib.guest_excerpt. The answer is one message in that chat: the article of
// answerGuestQuery, or an edit of the "⏳ Работаю…" placeholder by its inline id.

import { createHash } from "node:crypto";
import { parts, type Part } from "./format.ts";
import type { TgMessage } from "./ingress.ts";

export const GROUP_LIMIT = 1500;
export const GUEST_MORE = "\n\n…полностью - в личке";
export const GUEST_PLACEHOLDER = "⏳ Работаю…";

/** Where a guest answer goes. Stored as JSON on routes and outbox rows. */
export type GuestTarget = { queryId: string; inlineId: string | null; title: string };

export type GuestMessage = TgMessage & {
  guest_query_id?: string;
  guest_inline_message_id?: string;
  guest_bot_caller_user?: { id: number };
  chat: TgMessage["chat"] & { first_name?: string; last_name?: string; username?: string };
};

/** Only the owner's calls with a query id are taken; anything else is ignored silently. */
export function acceptGuest(msg: GuestMessage, ownerId: number): boolean {
  const caller = msg.guest_bot_caller_user ?? msg.from;
  return caller?.id === ownerId && !!msg.guest_query_id && typeof msg.chat?.id === "number";
}

export function guestTitle(chat: GuestMessage["chat"]): string {
  return chat.title || [chat.first_name, chat.last_name].filter(Boolean).join(" ") || chat.username || String(chat.id);
}

/** The call text without "@bot". */
export function stripBotMention(text: string, botUsername: string): string {
  return botUsername ? text.split(`@${botUsername}`).join("").trim() : text.trim();
}

export const guestRule = () =>
  "(Бота в этом чате нет: владелец вызвал его через Guest Mode. Ответь одним сообщением, " +
  `ответ уйдёт в чат целиком (до ${GROUP_LIMIT} знаков, полный текст бот продублирует владельцу в личку). ` +
  "Это общий чат с другими людьми: только суть, коротко; личное, финансы и рабочее не раскрывай.)";

export function guestArticle(queryId: string, content: Record<string, unknown>) {
  return {
    guest_query_id: queryId,
    result: {
      type: "article", id: createHash("sha1").update(queryId).digest("hex").slice(0, 32),
      title: "Точи", input_message_content: content,
    },
  };
}

/** One part that fits the guest chat; a cut one ends with GUEST_MORE. */
export function guestExcerpt(text: string, limit = GROUP_LIMIT): { part: Part; shortened: boolean } {
  const all = parts(text, limit);
  if (all.length === 1) return { part: all[0], shortened: false };
  const first = parts(text, limit - GUEST_MORE.length)[0];
  return { part: { text: first.text + GUEST_MORE, entities: first.entities }, shortened: true };
}

export const ownerCopy = (title: string, text: string) => `Полный ответ для «${title}»:\n\n${text}`;
