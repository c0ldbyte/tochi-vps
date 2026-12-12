import assert from "node:assert/strict";
import { mkdtempSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { addAnswer, cardButtons, freeTextQuestion } from "../src/cards.ts";
import { TelegramError, createTelegram, redact, retryDelayMs } from "../src/telegram.ts";

const TOKEN = "123456:" + "demo".repeat(9);

function tokenFile() {
  const path = join(mkdtempSync(join(tmpdir(), "tochi-tg-")), "token");
  writeFileSync(path, `  ${TOKEN}\n`);
  return path;
}

test("redaction removes the token and token-shaped strings", () => {
  assert.equal(redact(`GET https://api.telegram.org/bot${TOKEN}/getMe failed`, TOKEN), "GET https://api.telegram.org/bot<token>/getMe failed");
  assert.equal(redact(`leak ${TOKEN}`), "leak <token>");
});

test("network errors never carry the token; the file is trimmed", async () => {
  const urls: string[] = [];
  const tg = createTelegram(tokenFile, (async (url: string) => {
    urls.push(url);
    throw new Error(`connect ECONNREFUSED for ${url}`);
  }) as any);
  await assert.rejects(tg.call("getMe", {}), (error: any) => {
    assert.ok(error instanceof TelegramError);
    assert.equal(error.status, 0);
    assert.ok(!error.message.includes(TOKEN));
    return true;
  });
  assert.ok(urls[0].endsWith(`/bot${TOKEN}/getMe`));
});

test("rejected entities fall back to plain text, other errors do not", async () => {
  const bodies: any[] = [];
  let reply = { ok: false, error_code: 400, description: "Bad Request: can't parse entities" } as any;
  const tg = createTelegram(tokenFile, (async (_url: string, init: any) => {
    bodies.push(JSON.parse(init.body));
    const body = reply;
    reply = { ok: true, result: { message_id: 1 } };
    return new Response(JSON.stringify(body));
  }) as any);
  await tg.sendPart(1, { text: "текст", entities: [{ type: "bold", offset: 0, length: 5 }] });
  assert.equal(bodies.length, 2);
  assert.ok("entities" in bodies[0]);
  assert.ok(!("entities" in bodies[1]));

  const forbidden = createTelegram(tokenFile, (async () =>
    new Response(JSON.stringify({ ok: false, error_code: 403, description: "Forbidden" }))) as any);
  await assert.rejects(forbidden.sendPart(1, { text: "x", entities: [{ type: "bold", offset: 0, length: 1 }] }), /403/);
});

test("retry policy: 429 waits retry_after, transient errors back off 5→60s, others are permanent", () => {
  assert.equal(retryDelayMs(new TelegramError("m", 429, "slow", 7), 0), 7000);
  assert.equal(retryDelayMs(new TelegramError("m", 0, "net"), 0), 5000);
  assert.equal(retryDelayMs(new TelegramError("m", 409, "conflict"), 1), 10_000);
  assert.equal(retryDelayMs(new TelegramError("m", 502, "bad gateway"), 9), 60_000);
  assert.equal(retryDelayMs(new TelegramError("m", 400, "bad"), 0), null);
});

test("cards: approval buttons follow availableDecisions; questions collect answers", () => {
  const approval = { payload: { kind: "approval", availableDecisions: ["allow_once", "deny"], subject: { kind: "command", command: "rm -rf x" } } };
  assert.deepEqual(cardButtons(approval).map((b) => b.choice), [{ kind: "decision", decision: "allow_once" }, { kind: "decision", decision: "deny" }]);

  const question = { payload: { kind: "user_question", questions: [
    { id: "q1", prompt: "Цвет?", allowFreeText: false, multiSelect: false, options: [{ label: "Синий", value: "blue" }] },
    { id: "q2", prompt: "Почему?", allowFreeText: true, multiSelect: false },
  ] } };
  assert.equal(cardButtons(question)[0].label, "q1: Синий");
  let step = addAnswer(question, {}, "q1", { selected: ["blue"] });
  assert.equal(step.resolution, null);
  assert.equal(freeTextQuestion(question, step.answers), "q2");
  step = addAnswer(question, step.answers, "q2", { selected: [], freeText: "нравится" });
  assert.deepEqual(step.resolution, { kind: "user_answer", answers: { q1: { selected: ["blue"] }, q2: { selected: [], freeText: "нравится" } } });
});
