// Single-owner policy. Check it both before writing to SQLite and after a restart.
import { acceptGuest, type GuestMessage } from "./guest.ts";
import { classify, type TgMessage } from "./ingress.ts";

export type Access = { botUsername: string; allowGroups: boolean; allowGuests: boolean };
export type Incoming = {
  update_id: number;
  callback_query?: { from?: { id: number }; message?: TgMessage };
  guest_message?: GuestMessage;
  message?: TgMessage;
};

export function parseOwnerId(value: string): number {
  if (!/^[1-9]\d*$/.test(value) || !Number.isSafeInteger(Number(value))) {
    throw new Error("owner_id must contain one positive Telegram user ID");
  }
  return Number(value);
}

export function acceptUpdate(update: Incoming, owner: number, config: Access): boolean {
  const callback = update.callback_query;
  if (callback) {
    const chat = callback.message?.chat;
    return callback.from?.id === owner && chat?.type === "private" && chat.id === owner;
  }
  if (update.guest_message) return config.allowGuests && acceptGuest(update.guest_message, owner);
  if (!update.message?.chat) return false;
  const where = classify(update.message, owner, config.botUsername);
  return where === "dm" || (where === "group" && config.allowGroups);
}

// If access was revoked, also block any previously queued replies to that chat.
export function allowDelivery(row: { chat_id: number; guest?: string | null }, owner: number, config: Access): boolean {
  if (row.guest) return config.allowGuests && row.chat_id === owner;
  return row.chat_id === owner || (config.allowGroups && row.chat_id < 0);
}
