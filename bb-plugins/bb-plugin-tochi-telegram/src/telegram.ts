// Minimal Telegram Bot API client. The token is read from a file on every call
// and never appears in errors: every message passes through redact().

import { readFile, writeFile } from "node:fs/promises";
import type { Part } from "./format.ts";

const API = "https://api.telegram.org";
export const MAX_DOWNLOAD_BYTES = 20 * 1024 * 1024;

export class TelegramError extends Error {
  method: string;
  status: number; // HTTP/Bot API error code; 0 = network failure
  retryAfter: number | null;
  constructor(method: string, status: number, description: string, retryAfter: number | null = null) {
    super(`${method}: ${status} ${description}`);
    this.method = method;
    this.status = status;
    this.retryAfter = retryAfter;
  }
}

/** Removes the token (and anything shaped like a bot token) from text. */
export function redact(text: string, token?: string): string {
  let result = text;
  if (token) result = result.split(token).join("<token>");
  return result.replace(/\d{5,}:[A-Za-z0-9_-]{30,}/g, "<token>");
}

export async function readSecretFile(path: string): Promise<string> {
  let value: string;
  try {
    value = (await readFile(path, "utf8")).trim();
  } catch (error) {
    throw new Error(`cannot read ${path}: ${(error as NodeJS.ErrnoException).code ?? "error"}`);
  }
  if (!value) throw new Error(`${path} is empty`);
  return value;
}

/**
 * How long to wait before retrying, or null when the error is permanent.
 * 429 → retry_after; network errors, 409 and 5xx → backoff 5→60s.
 */
export function retryDelayMs(error: unknown, attempt: number): number | null {
  if (!(error instanceof TelegramError)) return null;
  if (error.status === 429) return Math.max(1, error.retryAfter ?? 5) * 1000;
  if (error.status === 0 || error.status === 409 || error.status >= 500) {
    return Math.min(60, 5 * 2 ** Math.min(attempt, 4)) * 1000;
  }
  return null;
}

export type Telegram = ReturnType<typeof createTelegram>;
type Fetch = typeof fetch;

export function createTelegram(tokenFile: () => string, fetchImpl: Fetch = fetch) {
  async function call<T = any>(method: string, params: Record<string, unknown>, timeoutMs = 30_000, signal?: AbortSignal): Promise<T> {
    const token = await readSecretFile(tokenFile());
    let response: Response;
    try {
      response = await fetchImpl(`${API}/bot${token}/${method}`, {
        method: "POST", redirect: "error",
        headers: { "content-type": "application/json" },
        body: JSON.stringify(params),
        signal: signal ? AbortSignal.any([signal, AbortSignal.timeout(timeoutMs)]) : AbortSignal.timeout(timeoutMs),
      });
    } catch (error) {
      throw new TelegramError(method, 0, redact(String((error as Error).message ?? error), token));
    }
    const body = (await response.json().catch(() => null)) as any;
    if (!body?.ok) {
      const description = redact(String(body?.description ?? response.statusText), token);
      throw new TelegramError(method, body?.error_code ?? response.status, description, body?.parameters?.retry_after ?? null);
    }
    return body.result as T;
  }

  /** If Telegram rejects the markup, deliver the same text without entities. */
  async function callWithEntities<T = any>(method: string, params: Record<string, unknown>): Promise<T> {
    try {
      return await call<T>(method, params);
    } catch (error) {
      const rejected = error instanceof TelegramError && error.status === 400 && /entit/i.test(error.message);
      if (!rejected || !("entities" in params)) throw error;
      const { entities: _dropped, ...plain } = params;
      return call<T>(method, plain);
    }
  }

  function sendPart(chatId: number, part: Part, extra: Record<string, unknown> = {}) {
    const params: Record<string, unknown> = { chat_id: chatId, text: part.text, ...extra };
    if (part.entities.length) params.entities = part.entities;
    return callWithEntities<{ message_id: number }>("sendMessage", params);
  }

  /** Downloads a file by file_id into `target`. Returns the byte count. */
  async function download(fileId: string, target: string): Promise<number> {
    const file = await call<{ file_path?: string; file_size?: number }>("getFile", { file_id: fileId });
    if (!file.file_path) throw new TelegramError("getFile", 400, "no file_path");
    if ((file.file_size ?? 0) > MAX_DOWNLOAD_BYTES) throw new TelegramError("download", 400, "file too big");
    const token = await readSecretFile(tokenFile());
    let response: Response;
    try {
      response = await fetchImpl(`${API}/file/bot${token}/${file.file_path}`, { redirect: "error", signal: AbortSignal.timeout(120_000) });
    } catch (error) {
      throw new TelegramError("download", 0, redact(String((error as Error).message ?? error), token));
    }
    if (!response.ok) throw new TelegramError("download", response.status, response.statusText);
    if (Number(response.headers.get("content-length")) > MAX_DOWNLOAD_BYTES) throw new TelegramError("download", 400, "file too big");
    const bytes = Buffer.from(await response.arrayBuffer());
    if (bytes.length > MAX_DOWNLOAD_BYTES) throw new TelegramError("download", 400, "file too big");
    await writeFile(target, bytes, { mode: 0o600 });
    return bytes.length;
  }

  return { call, callWithEntities, sendPart, download };
}
