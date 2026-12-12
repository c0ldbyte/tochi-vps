// tochi-telegram: Telegram bridge for the personal assistant "Точи".
//
// Inbound: owner DM / group mentions → the assistant thread (R8).
// Outbound: finished turns of the assistant and routine threads → Telegram via an outbox (R9).
// Agent mode (`agentSlug` set): the agent's chat in the Agents plugin replaces the
// assistant thread: inbound goes through chat.send, outbound is new chat entries.
// Interactions: approvals / questions / plugin forms → owner DM cards with buttons (R10).
//
// Only one process may poll the bot. Manual CLI sends also work when polling is off.

import { existsSync } from "node:fs";
import { mkdir, readFile } from "node:fs/promises";
import { homedir } from "node:os";
import { join } from "node:path";
import type { BbPluginApi } from "@get-bb/plugin-sdk";
import { z } from "zod";
import { acceptUpdate, allowDelivery, parseOwnerId, type Incoming } from "./src/access.ts";
import { clientKey, deskThreadOf, entryNumber, mimeType, planPage, type ChatEntry } from "./src/agent.ts";
import { cardButtons, cardText, addAnswer, freeTextQuestion, isPluginForm, type Answers, type Choice } from "./src/cards.ts";
import { hasVisibleText, parseMarker, parts, stripQuietMarkers, visibleText } from "./src/format.ts";
import { deliver } from "./src/outbox.ts";
import { GUEST_PLACEHOLDER, acceptGuest, guestArticle, guestTitle, stripBotMention, type GuestMessage, type GuestTarget } from "./src/guest.ts";
import { attachments, buildPrompt, classify, forwardedAuthor, header, messageText, type TgMessage, type Where } from "./src/ingress.ts";
import { CHOSEN, MIGRATIONS, callbackData, createStore, type TokenRow, type TurnResult } from "./src/store.ts";
import { MAX_DOWNLOAD_BYTES, TelegramError, createTelegram, readSecretFile, redact, retryDelayMs } from "./src/telegram.ts";

const CATCHUP_MS = 60_000;
const AGENTS_PLUGIN = "agents";
const AGENT_PAGE = 200;
const FAIL_PREFIX = "❌ ход упал: ";

const splitList = (value: string) => new Set(value.split(",").map((s) => s.trim()).filter(Boolean));
const errorText = (error: unknown) => redact(error instanceof Error ? error.message : String(error));

/** Sleep that wakes early on abort or on wake(). */
function createWaker() {
  let wakeUp: (() => void) | null = null;
  return {
    wake: () => wakeUp?.(),
    sleep: (ms: number, signal: AbortSignal) => new Promise<void>((resolve) => {
      if (signal.aborted) return resolve();
      const done = () => { clearTimeout(timer); signal.removeEventListener("abort", done); wakeUp = null; resolve(); };
      const timer = setTimeout(done, ms);
      signal.addEventListener("abort", done, { once: true });
      wakeUp = done;
    }),
  };
}

export default async function plugin(bb: BbPluginApi) {
  const privateDir = join(homedir(), "tg-chief", ".private");
  const settings = bb.settings.define({
    allowGroups: { type: "boolean", label: "Allow owner mentions and replies in group chats", default: false },
    allowGuests: { type: "boolean", label: "Allow the owner to call the bot in Guest Mode", default: false },
    enabled: { type: "boolean", label: "Enabled (poll Telegram and deliver)", default: false },
    tokenFile: { type: "string", label: "Bot token file", default: join(privateDir, "token") },
    ownerIdFile: { type: "string", label: "Owner id file", default: join(privateDir, "owner_id") },
    botUsername: { type: "string", label: "Bot username (without @)", default: "" },
    assistantThreadId: { type: "string", label: "Assistant thread id", default: "" },
    agentSlug: { type: "string", label: "Agent slug (Agents plugin); when set, used instead of the assistant thread", default: "" },
    routineThreadIds: { type: "string", label: "Routine thread ids (comma-separated)", default: "" },
    routineProjectIds: { type: "string", label: "Routine project ids (comma-separated)", default: "" },
    timezone: { type: "string", label: "Timezone for message headers", default: "UTC" },
  });
  const config = await settings.get();
  const db = bb.storage.database();
  bb.storage.migrate(db, MIGRATIONS);
  const store = createStore(db);
  const tg = createTelegram(() => config.tokenFile);
  const ownerId = async () => parseOwnerId(await readSecretFile(config.ownerIdFile));

  const agentSlug = config.agentSlug.trim();
  const agentKey = agentSlug ? `agent:${agentSlug}` : "";
  const assistantId = agentSlug ? "" : config.assistantThreadId.trim();
  const routineIds = splitList(config.routineThreadIds);
  const routineProjects = splitList(config.routineProjectIds);

  function noteError(context: string, error: unknown) {
    const text = `${context}: ${errorText(error)}`;
    store.set("last_error", `${new Date().toISOString()} ${text}`);
    bb.log.warn(text);
  }

  const callAgents = (method: string, input: Record<string, unknown>): Promise<any> =>
    bb.sdk.plugins.callRpc({ pluginId: AGENTS_PLUGIN, method, input: input as any, outputSchema: z.any() });

  // ---------- CLI ----------

  bb.cli.register({
    name: "tochi-telegram",
    summary: "Telegram bridge for Точи: status and a test message",
    commands: [
      { name: "status", summary: "Show bridge status", usage: "bb tochi-telegram status" },
      { name: "send", summary: "Send a message to the owner DM", usage: "bb tochi-telegram send <text>" },
    ],
    async run(argv) {
      const [command, ...rest] = argv;
      if (command === "status") {
        const counts = store.counts();
        const lines = [
          `enabled: ${config.enabled}`,
          `last poll ok: ${store.get("last_poll_ok") ?? "never"}`,
          `outbox: pending ${counts.outboxPending}, failed ${counts.outboxFailed}`,
          `inbox pending: ${counts.inboxPending}, open cards: ${counts.cardsOpen}`,
          `last error: ${redact(store.get("last_error") ?? "none")}`,
        ];
        if (agentSlug) {
          const cursor = store.cursor(agentKey);
          const last = await callAgents("chat.list", { slug: agentSlug, limit: 1 })
            .then((out) => out.entries.at(-1)?.id ?? "none", (error) => `error: ${errorText(error)}`);
          lines.push(`agent mode: ${agentSlug}, cursor ${cursor ?? "unset"}, last chat entry ${last}, desk thread ${store.get(`desk:${agentKey}`) ?? "unknown"}`);
        } else {
          lines.push(`agent mode: off (assistant thread ${assistantId || "unset"})`);
        }
        return { exitCode: 0, stdout: lines.join("\n") };
      }
      if (command === "send" && rest.length) {
        try {
          const [clean, spec] = parseMarker(stripQuietMarkers(rest.join(" ")).trim());
          const list = parts(visibleText(clean, spec, false)).filter((part) => hasVisibleText(part.text));
          if (!list.length) return { exitCode: 0, stdout: "nothing to send" };
          const owner = await ownerId();
          for (const part of list) await tg.sendPart(owner, part);
          return { exitCode: 0, stdout: "sent" };
        } catch (error) {
          return { exitCode: 1, stderr: errorText(error) };
        }
      }
      return { exitCode: 1, stderr: "Usage: bb tochi-telegram status | send <text>" };
    },
  });

  if (!config.enabled) {
    bb.log.info("disabled: no Telegram polling and no delivery");
    return;
  }
  if (!assistantId && !agentSlug) {
    bb.status.needsConfiguration("Set agentSlug or assistantThreadId before enabling the bridge");
    return;
  }
  try {
    await ownerId();
    await readSecretFile(config.tokenFile);
    new Intl.DateTimeFormat("en", { timeZone: config.timezone });
  } catch (error) {
    bb.status.needsConfiguration(errorText(error));
    return;
  }
  if (!store.get("enabled_at")) store.set("enabled_at", String(Date.now()));

  const isWatchedId = (threadId: string) => threadId === assistantId || routineIds.has(threadId);
  async function isWatched(threadId: string, projectId?: string): Promise<boolean> {
    if (isWatchedId(threadId)) return true;
    if (routineProjects.size === 0) return false;
    const project = projectId ?? (await bb.sdk.threads.get({ threadId })).projectId;
    return routineProjects.has(project);
  }

  // Agent mode: the agent's own threads (front desk, workers) get approval cards.
  // Their turns are not delivered directly: the agent's chat is.
  const agentThreads = new Set<string>();
  async function isAgentThread(threadId: string): Promise<boolean> {
    if (!agentSlug) return false;
    if (agentThreads.has(threadId)) return true;
    const out = (await callAgents("bindings.forThreads", { keys: [threadId] }))?.[threadId];
    const mine = out?.worker?.slug === agentSlug;
    if (mine) agentThreads.add(threadId);
    return mine;
  }

  const outboxWaker = createWaker();
  const inboxWaker = createWaker();

  // ---------- R9: finished turns → outbox ----------

  /** The last agent message of a turn, scanning back from its turn/completed event. */
  async function finalText(threadId: string, seq: number, turnId: string): Promise<string | null> {
    let before = seq;
    for (let page = 0; page < 20; page++) {
      const rows = await bb.sdk.threads.events.list({
        threadId, beforeSeq: String(before), order: "desc", limit: "50", types: ["item/completed"],
      });
      for (const row of rows) {
        if (row.scope.kind === "turn" && row.scope.turnId !== turnId) return null;
        const item = (row.data as any).item;
        if (item?.type === "agentMessage" && item.text?.trim()) return item.text;
      }
      if (rows.length < 50) return null;
      before = rows[rows.length - 1].seq;
    }
    return null;
  }

  async function lastError(threadId: string, seq: number, turnId: string): Promise<string | null> {
    const [row] = await bb.sdk.threads.events.list({
      threadId, beforeSeq: String(seq), order: "desc", limit: "1", types: ["system/error"],
    });
    if (!row || (row.scope.kind === "turn" && row.scope.turnId !== turnId)) return null;
    return (row.data as any).message ?? null;
  }

  async function turnResult(threadId: string, row: any): Promise<TurnResult | null> {
    const base = { threadId, seq: row.seq, completedAt: row.createdAt, routed: threadId === assistantId };
    if (row.type === "client/turn/rejected") {
      return { ...base, turnId: `req:${row.data.requestId}`, text: FAIL_PREFIX + String(row.data.message ?? "").slice(0, 300) };
    }
    const turnId = row.scope.kind === "turn" ? row.scope.turnId : `seq:${row.seq}`;
    if (row.data.status === "interrupted") return null;
    if (row.data.status === "failed") {
      const error = row.data.error?.message ?? (await lastError(threadId, row.seq, turnId)) ?? "без описания";
      return { ...base, turnId, text: FAIL_PREFIX + error.slice(0, 300) };
    }
    const text = await finalText(threadId, row.seq, turnId);
    return text ? { ...base, turnId, text } : null;
  }

  async function syncThreadNow(threadId: string) {
    const owner = await ownerId();
    let cursor = store.cursor(threadId);
    if (cursor === null) {
      // New to us: threads created after enabling start from 0, older ones from "now".
      const thread = await bb.sdk.threads.get({ threadId });
      if (thread.createdAt >= Number(store.get("enabled_at"))) cursor = 0;
      else cursor = (await bb.sdk.threads.events.list({ threadId, order: "desc", limit: "1" }))[0]?.seq ?? 0;
      store.setCursor(threadId, cursor);
    }
    while (true) {
      const rows = await bb.sdk.threads.events.list({
        threadId, afterSeq: String(cursor), order: "asc", limit: "100", types: ["turn/completed", "client/turn/rejected"],
      });
      for (const row of rows) {
        const turn = await turnResult(threadId, row);
        if (turn) store.enqueueTurn(turn, owner);
        else store.setCursor(threadId, row.seq);
        cursor = row.seq;
      }
      if (rows.length < 100) break;
    }
    outboxWaker.wake();
  }

  // One sync per thread at a time: events and the catch-up timer can overlap.
  const running = new Map<string, Promise<void>>();
  function serial(key: string, run: () => Promise<void>): Promise<void> {
    const previous = running.get(key) ?? Promise.resolve();
    const next = previous.then(run).catch((error) => noteError(`sync ${key}`, error));
    running.set(key, next);
    return next;
  }
  const syncThread = (threadId: string) => serial(threadId, () => syncThreadNow(threadId));

  // ---------- agent mode: new chat entries → outbox ----------

  async function syncAgentNow() {
    const owner = await ownerId();
    let cursor = store.cursor(agentKey);
    if (cursor === null) {
      // First run: start from the newest entry, never replay the chat's history.
      const out = await callAgents("chat.list", { slug: agentSlug, limit: 1 });
      cursor = entryNumber(out.entries.at(-1)?.id) ?? 0;
      store.setCursor(agentKey, cursor);
    }
    let after = cursor;
    for (let page = 0; page < 50; page++) {
      const input: Record<string, unknown> = { slug: agentSlug, limit: AGENT_PAGE };
      if (after > 0) input.after = `c_${String(after).padStart(6, "0")}`;
      const out = await callAgents("chat.list", input);
      const entries = out.entries as ChatEntry[];
      const plan = planPage(entries, cursor, Date.now());
      for (const item of plan.sends) {
        store.enqueueAgentEntry({
          key: agentKey, entryId: item.entry.id, at: Date.parse(item.entry.ts), text: item.text,
          taskRef: item.taskRef, consumesRoute: item.consumesRoute,
        }, owner);
      }
      for (const entry of entries) {
        const desk = deskThreadOf(entry);
        if (desk) store.set(`desk:${agentKey}`, desk);
      }
      if (plan.cursor > cursor) {
        store.setCursor(agentKey, plan.cursor);
        cursor = plan.cursor;
      }
      const last = entryNumber(entries.at(-1)?.id) ?? after;
      if (!out.hasNewer || last <= after) break;
      after = last;
    }
    outboxWaker.wake();
  }

  const syncAgent = () => serial(agentKey, syncAgentNow);

  // The agent writes its chat entry right after a thread goes idle: look now and a bit later.
  let agentTimers: ReturnType<typeof setTimeout>[] = [];
  function syncAgentSoon() {
    if (!agentSlug || agentTimers.length) return;
    agentTimers = [1_500, 8_000].map((ms, i, all) => setTimeout(() => {
      if (i === all.length - 1) agentTimers = [];
      void syncAgent();
    }, ms));
  }

  async function onThreadEvent(threadId: string, projectId?: string) {
    syncAgentSoon();
    try {
      if (await isWatched(threadId, projectId)) await syncThread(threadId);
    } catch (error) {
      noteError(`event ${threadId}`, error);
    }
  }

  bb.events.on("thread.idle", ({ thread }) => onThreadEvent(thread.id, thread.projectId));
  bb.events.on("thread.failed", ({ thread }) => onThreadEvent(thread.id, thread.projectId));
  bb.events.on("turn.failed", ({ threadId }) => onThreadEvent(threadId));

  bb.background.service("outbox", {
    async start(signal) {
      let attempt = 0;
      while (!signal.aborted) {
        let waitMs = 5_000;
        for (const row of store.pendingOutbox()) {
          try {
            if (!allowDelivery(row, await ownerId(), config)) {
              store.finishOutbox(row.id, "failed", "Destination no longer allowed by Telegram settings");
              continue;
            }
            await deliver(store, tg.sendPart, row, sendGuest);
            attempt = 0;
          } catch (error) {
            noteError(`outbox ${row.id}`, error);
            const delay = retryDelayMs(error, attempt);
            if (delay === null) {
              store.failOutboxAttempt(row.id, errorText(error));
              waitMs = 1_000;
              continue;
            }
            attempt++;
            waitMs = delay;
            break;
          }
        }
        await outboxWaker.sleep(waitMs, signal);
      }
    },
  });

  // ---------- R10: pending interactions → cards ----------

  async function postCard(interaction: any, threadTitle?: string | null) {
    if (interaction.status !== "pending") return;
    store.addCard(interaction.id, interaction.threadId, interaction);
    if (store.card(interaction.id)?.status !== "new") return;
    const owner = await ownerId();
    const title = threadTitle ?? (await bb.sdk.threads.get({ threadId: interaction.threadId })).title ?? interaction.threadId;
    const keyboard = cardButtons(interaction).map((button) => [{
      text: button.label.slice(0, 64),
      callback_data: callbackData(store.addToken("ia", interaction.id, JSON.stringify(button.choice), button.label, owner, null)),
    }]);
    const params: Record<string, unknown> = { chat_id: owner, text: redact(cardText(interaction, title, keyboard.length > 0)) };
    if (keyboard.length) params.reply_markup = { inline_keyboard: keyboard };
    const message = await tg.call<{ message_id: number }>("sendMessage", params);
    store.cardSent(interaction.id, owner, message.message_id);
  }

  bb.events.on("interaction.pending", async ({ thread, interaction }) => {
    try {
      if (await isWatched(thread.id, thread.projectId) || await isAgentThread(thread.id)) await postCard(interaction, thread.title);
    } catch (error) {
      noteError(`card ${interaction.id}`, error);
    }
  });

  async function closeCard(message: any, label: string) {
    const text = `${messageText(message)}\n\n✅ ${label}`.slice(0, 4000);
    await tg.call("editMessageText", { chat_id: message.chat.id, message_id: message.message_id, text })
      .catch((error) => noteError("edit card", error));
  }

  async function resolveInteraction(card: { thread_id: string; interaction_id: string }, resolution: any) {
    await bb.sdk.threads.interactions.resolve({ threadId: card.thread_id, interactionId: card.interaction_id, resolution });
    store.setCardStatus(card.interaction_id, "answered");
  }

  async function pressInteraction(token: TokenRow, message: any, answer: (text: string) => Promise<void>) {
    const card = store.card(token.ref);
    if (!card) return answer("Кнопка устарела");
    const interaction: any = await bb.sdk.threads.interactions.get({ threadId: card.thread_id, interactionId: card.interaction_id });
    if (interaction.status !== "pending") {
      store.setCardStatus(card.interaction_id, "closed");
      await answer("уже отвечено");
      return closeCard(message, "уже отвечено");
    }
    const choice = JSON.parse(token.value) as Choice;
    if (choice.kind === "decision") {
      const resolution = choice.decision === "deny"
        ? { decision: "deny" }
        : { decision: choice.decision, grantedPermissions: null };
      await resolveInteraction(card, resolution);
    } else {
      const result = addAnswer(interaction, JSON.parse(card.answers) as Answers, choice.questionId, { selected: [choice.value] });
      store.setCardAnswers(card.interaction_id, result.answers);
      if (!result.resolution) return answer(`Принято: ${token.label}. Остались вопросы`);
      await resolveInteraction(card, result.resolution);
    }
    await answer("Готово");
    await closeCard(message, token.label);
  }

  /** A text reply to a card answers a free-text question or a plugin form. */
  async function answerCardText(card: { thread_id: string; interaction_id: string; answers: string }, msg: TgMessage) {
    const text = messageText(msg).trim();
    if (!text) return "ignored" as const;
    const ids = { threadId: card.thread_id, interactionId: card.interaction_id };
    const interaction: any = await bb.sdk.threads.interactions.get(ids);
    if (interaction.status !== "pending") {
      await tg.call("sendMessage", { chat_id: msg.chat.id, text: "уже отвечено", reply_parameters: { message_id: msg.message_id } });
      return "done" as const;
    }
    const kind = interaction.payload?.kind;
    if (isPluginForm(interaction)) {
      await bb.sdk.threads.interactions.respond({ ...ids, value: { text } });
      store.setCardStatus(card.interaction_id, "answered");
    } else if (kind === "user_question") {
      const answers = JSON.parse(card.answers) as Answers;
      const questionId = freeTextQuestion(interaction, answers);
      if (!questionId) return "ignored" as const;
      const result = addAnswer(interaction, answers, questionId, { selected: [], freeText: text });
      store.setCardAnswers(card.interaction_id, result.answers);
      if (result.resolution) await resolveInteraction(card, result.resolution);
      else return "done" as const;
    } else if (typeof kind === "string" && kind.includes("/")) {
      await resolveInteraction(card, { kind: "request_answer", value: text });
    } else {
      return "ignored" as const; // approvals are answered with buttons only
    }
    if (msg.reply_to_message) await closeCard(msg.reply_to_message, text.slice(0, 200));
    return "done" as const;
  }

  // ---------- R8: inbound ----------

  async function sendToAssistant(
    threadId: string, chatId: number, messageId: number | null, isPrivate: boolean, input: any[], guest: string | null = null,
  ) {
    const routeId = threadId === assistantId ? store.addRoute(threadId, chatId, messageId, isPrivate, guest) : null;
    try {
      await bb.sdk.threads.send({ threadId, mode: "queue-if-active", input });
    } catch (error) {
      if (routeId !== null) store.dropRoute(routeId);
      throw error;
    }
  }

  async function sendToAgent(
    chatId: number, messageId: number | null, isPrivate: boolean, seed: string, text: string,
    files: unknown[] = [], replyEntry: string | null = null, guest: string | null = null,
  ) {
    const routeId = store.addRoute(agentKey, chatId, messageId, isPrivate, guest);
    try {
      await callAgents("chat.send", {
        slug: agentSlug, clientKey: clientKey(seed), text: text.slice(0, 20_000), attachments: files, replyTo: null, replyEntry,
      });
    } catch (error) {
      store.dropRoute(routeId);
      throw error;
    }
  }

  async function transcribe(path: string): Promise<string | null> {
    try {
      const bytes = await readFile(path);
      const result = await bb.sdk.system.transcribeVoice({ file: new Blob([bytes], { type: "audio/ogg" }) });
      return result.text.trim() || null;
    } catch (error) {
      noteError("transcribe", error);
      return null;
    }
  }

  async function forward(msg: TgMessage, where: Where, owner: number, updateId: number, guest: GuestTarget | null = null) {
    const guestJson = guest ? JSON.stringify(guest) : null;
    const dir = join(bb.storage.experimental_directory(), "inbox");
    await mkdir(dir, { recursive: true, mode: 0o700 });
    const files: string[] = [];
    const notes: string[] = [];
    const media: any[] = [];
    const agentFiles: unknown[] = [];
    for (const [n, file] of attachments(msg).entries()) {
      if ((file.size ?? 0) > MAX_DOWNLOAD_BYTES) {
        notes.push(`[${file.name}: файл больше 20 МБ, не скачан]`);
        continue;
      }
      const target = join(dir, `${updateId}-${n}-${file.name.replace(/[^\w.-]+/g, "_")}`);
      try {
        if (!existsSync(target)) await tg.download(file.fileId, target);
      } catch (error) {
        noteError(`download ${file.name}`, error);
        notes.push(/too big/i.test(errorText(error)) ? `[${file.name}: файл больше 20 МБ, не скачан]` : `[${file.name}: не удалось скачать]`);
        continue;
      }
      files.push(target);
      media.push(file.kind === "image" ? { type: "localImage", path: target } : { type: "localFile", path: target, name: file.name });
      agentFiles.push({
        type: file.kind === "image" ? "localImage" : "localFile", path: target, name: file.name, mimeType: mimeType(file.name, file.kind, file.mime),
      });
      if (file.kind === "voice") {
        const text = await transcribe(target);
        if (text) notes.push(`[расшифровка голосового: ${text}]`);
      }
    }
    const text = buildPrompt({
      msg, where, ownerId: owner, botUsername: config.botUsername, timezone: config.timezone, date: new Date(), files, notes,
    });
    if (agentSlug) {
      // A reply to one of our messages names its chat entry: the agent takes the task from it.
      const replied = msg.reply_to_message && store.turnOfMessage(agentKey, msg.chat.id, msg.reply_to_message.message_id);
      const replyEntry = replied && /^c_\d{6,}$/.test(replied) ? replied : null;
      await sendToAgent(msg.chat.id, msg.message_id, where === "dm", `tg:${updateId}`, text, agentFiles, replyEntry, guestJson);
      return;
    }
    await sendToAssistant(assistantId, msg.chat.id, msg.message_id, where === "dm", [{ type: "text", text, mentions: [] }, ...media], guestJson);
  }

  /** choices / confirm buttons under an assistant answer: the press becomes an owner message. */
  async function pressMarker(token: TokenRow, message: any, answer: (text: string) => Promise<void>) {
    const problem = store.claimToken(token.token, message.chat.id);
    if (problem) return answer(problem === "expired" ? "Кнопка устарела" : "уже отвечено");
    const yes = token.value === "yes";
    const body = token.kind === "choice" ? token.value : `${yes ? "Подтверждаю" : "Отмена"}: ${token.label}`;
    const text = `${header("dm", undefined, new Date(), config.timezone)}\n${body}`;
    try {
      if (agentSlug && token.ref === agentKey) await sendToAgent(message.chat.id, null, true, `tok:${token.token}`, text);
      else await sendToAssistant(token.ref, message.chat.id, null, true, [{ type: "text", text, mentions: [] }]);
    } catch (error) {
      store.unclaimToken(token.token);
      await answer("Не удалось передать, попробуй ещё раз");
      throw error;
    }
    const siblings = (message.reply_markup?.inline_keyboard ?? []).flat()
      .map((button: any) => String(button.callback_data ?? ""))
      .filter((data: string) => data.startsWith("t:"))
      .map((data: string) => data.slice(2));
    store.useSiblings(siblings);
    await answer("Передал");
    const label = token.kind === "choice" ? token.value : yes ? "Да" : "Нет";
    await tg.call("editMessageReplyMarkup", {
      chat_id: message.chat.id, message_id: message.message_id,
      reply_markup: { inline_keyboard: [[{ text: `✅ ${label}`, callback_data: CHOSEN }]] },
    }).catch((error) => noteError("edit markup", error));
  }

  async function handleCallback(query: any, owner: number) {
    const message = query.message;
    if (query.from?.id !== owner || message?.chat?.type !== "private") return "ignored" as const;
    const answer = (text: string) => tg.call("answerCallbackQuery", { callback_query_id: query.id, text })
      .then(() => undefined, (error) => noteError("answerCallbackQuery", error));
    const data = String(query.data ?? "");
    if (!data.startsWith("t:")) {
      await answer(data === CHOSEN ? "Уже выбрано" : "");
      return "done" as const;
    }
    const token = store.token(data.slice(2));
    if (!token || token.chat_id !== owner) await answer("Кнопка устарела");
    else if (token.kind === "ia") await pressInteraction(token, message, answer);
    else await pressMarker(token, message, answer);
    return "done" as const;
  }

  // ---------- Guest Mode: the owner calls the bot in a chat it is not in ----------

  /**
   * Answers the guest query at once with "⏳ Работаю…" (the query expires quickly);
   * its inline id lets the real answer replace it later. Saved, so a retry reuses it.
   */
  async function guestPlaceholder(queryId: string): Promise<string | null> {
    const key = `guest:${queryId}`;
    const saved = store.get(key);
    if (saved !== null) return saved || null;
    let inlineId = "";
    try {
      const result = await tg.call<any>("answerGuestQuery", guestArticle(queryId, { message_text: GUEST_PLACEHOLDER }), 5_000);
      inlineId = typeof result?.inline_message_id === "string" ? result.inline_message_id : "";
    } catch (error) {
      noteError("guest placeholder", error);
    }
    store.set(key, inlineId);
    return inlineId || null;
  }

  async function handleGuest(msg: GuestMessage, owner: number, updateId: number): Promise<"done" | "ignored"> {
    if (!acceptGuest(msg, owner)) return "ignored";
    const title = guestTitle(msg.chat);
    const text = stripBotMention(messageText(msg), config.botUsername);
    if (!text && !attachments(msg).length && !msg.reply_to_message) return "ignored";
    const queryId = msg.guest_query_id!;
    const inlineId = msg.guest_inline_message_id || (await guestPlaceholder(queryId));
    const call: TgMessage = { ...msg, chat: { ...msg.chat, type: "guest", title }, text, caption: undefined };
    await forward(call, "guest", owner, updateId, { queryId, inlineId, title });
    return "done";
  }

  /** The answer into the guest chat: edit the placeholder, else answer the query itself. */
  async function sendGuest(target: GuestTarget, part: { text: string; entities: unknown[] }): Promise<boolean> {
    const noPreview = { is_disabled: true };
    const attempt = (withEntities: boolean) => {
      const entities = withEntities && part.entities.length ? { entities: part.entities } : {};
      if (target.inlineId) {
        return tg.call("editMessageText", { inline_message_id: target.inlineId, text: part.text, ...entities, link_preview_options: noPreview });
      }
      return tg.call("answerGuestQuery", guestArticle(target.queryId, { message_text: part.text, ...entities, link_preview_options: noPreview }));
    };
    try {
      await attempt(true).catch((error) => {
        if (error instanceof TelegramError && error.status === 400 && /entit/i.test(error.message)) return attempt(false);
        throw error;
      });
      return true;
    } catch (error) {
      if (error instanceof TelegramError && /not modified/i.test(error.message)) return true;
      if (retryDelayMs(error, 0) !== null) throw error; // network, 429, 5xx: the outbox retries
      noteError(`guest answer «${target.title}»`, error);
      return false;
    }
  }

  async function handleUpdate(update: any): Promise<"done" | "ignored"> {
    const owner = await ownerId();
    if (!acceptUpdate(update, owner, config)) return "ignored";
    if (update.callback_query) return handleCallback(update.callback_query, owner);
    if (update.guest_message) return handleGuest(update.guest_message as GuestMessage, owner, update.update_id);
    const msg = update.message as TgMessage | undefined; // edited messages and channel posts are never forwarded
    if (!msg) return "ignored";
    if (msg.chat.type === "private" && msg.from?.id === owner && msg.reply_to_message) {
      const card = store.cardByMessage(msg.chat.id, msg.reply_to_message.message_id);
      if (card) return forwardedAuthor(msg) ? "ignored" : answerCardText(card, msg);
    }
    const where = classify(msg, owner, config.botUsername);
    if (!where) return "ignored";
    // 👀 = «увидел». Fail-soft: без реакции сообщение всё равно уходит агенту.
    tg.call("setMessageReaction", {
      chat_id: msg.chat.id, message_id: msg.message_id, reaction: [{ type: "emoji", emoji: "👀" }],
    }).catch((error: unknown) => noteError("reaction", error));
    await forward(msg, where, owner, update.update_id);
    return "done";
  }

  bb.background.service("poller", {
    async start(signal) {
      let attempt = 0;
      const pause = createWaker();
      while (!signal.aborted) {
        try {
          const owner = await ownerId();
          const updates = await tg.call<Incoming[]>("getUpdates", {
            offset: store.offset(), timeout: 50, allowed_updates: ["message", "callback_query", ...(config.allowGuests ? ["guest_message"] : [])],
          }, 65_000, signal);
          store.saveUpdates(updates, (update) => acceptUpdate(update, owner, config));
          store.set("last_poll_ok", new Date().toISOString());
          attempt = 0;
          if (updates.length) inboxWaker.wake();
        } catch (error) {
          if (signal.aborted) return;
          noteError("getUpdates", error);
          await pause.sleep(retryDelayMs(error, attempt++) ?? 30_000, signal);
        }
      }
    },
  });

  bb.background.service("inbox", {
    async start(signal) {
      while (!signal.aborted) {
        const rows = store.pendingInbox();
        let waitMs = rows.length === 20 ? 0 : 5_000;
        for (const row of rows) {
          try {
            store.finishInbox(row.update_id, await handleUpdate(JSON.parse(row.payload)));
          } catch (error) {
            noteError(`update ${row.update_id}`, error);
            if (row.attempts + 1 >= 3) store.finishInbox(row.update_id, "error", errorText(error));
            else store.retryInbox(row.update_id, errorText(error));
            waitMs = 5_000;
            break;
          }
        }
        await inboxWaker.sleep(waitMs, signal);
      }
    },
  });

  // ---------- catch-up: events and interactions missed while we were down ----------

  async function watchedThreads(): Promise<Map<string, string | null>> {
    const threads = new Map<string, string | null>();
    for (const id of [assistantId, ...routineIds]) if (id) threads.set(id, null);
    for (const projectId of routineProjects) {
      for (const thread of await bb.sdk.threads.list({ projectId, archived: false, limit: 200 })) {
        threads.set(thread.id, thread.title ?? null);
      }
    }
    return threads;
  }

  /** Agent mode: threads that may hold a pending approval: the front desk and unfinished workers. */
  async function agentCardThreads(): Promise<Map<string, string | null>> {
    const threads = new Map<string, string | null>();
    const desk = store.get(`desk:${agentKey}`);
    if (desk) threads.set(desk, null);
    const out = await callAgents("tasks.list", { slug: agentSlug });
    for (const task of out.tasks ?? []) {
      if (task.threadId && (task.state === "running" || task.state === "needs_you")) threads.set(task.threadId, task.title ?? null);
    }
    return threads;
  }

  async function postPendingCards(threadId: string, title: string | null) {
    try {
      for (const interaction of await bb.sdk.threads.interactions.list({ threadId })) await postCard(interaction, title);
    } catch (error) {
      noteError(`interactions ${threadId}`, error);
    }
  }

  async function catchUp() {
    for (const [threadId, title] of await watchedThreads()) {
      await syncThread(threadId);
      await postPendingCards(threadId, title);
    }
    if (!agentSlug) return;
    await syncAgent();
    for (const [threadId, title] of await agentCardThreads()) await postPendingCards(threadId, title);
  }

  bb.background.service("catchup", {
    async start(signal) {
      const pause = createWaker();
      while (!signal.aborted) {
        await catchUp().catch((error) => noteError("catch-up", error));
        await pause.sleep(CATCHUP_MS, signal);
      }
    },
  });
}
