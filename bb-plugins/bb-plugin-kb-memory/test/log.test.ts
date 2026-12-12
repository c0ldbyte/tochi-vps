import assert from "node:assert/strict";
import { existsSync, mkdtempSync, readFileSync, writeFileSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { test } from "node:test";
import { formatEntry, isDuplicate, logNote, normalize, secretReason, today, withLock } from "../src/log.ts";

const INBOX = "inbox/agents";
const note = (text: string) => ({ agent: "tochi", topic: "bb/test", text, source: "тред DEMO-1" });

function kb() {
  const root = mkdtempSync(join(tmpdir(), "kb-log-"));
  writeFileSync(join(root, "decisions-log.md"), "- 2026-10-29 [project/demo] Файлы храним не дольше 30 дней. Обсуждение в чате.\n");
  return root;
}

test("entry format follows HOWTO-WRITE and stays on one line", () => {
  assert.equal(formatEntry("2026-12-11", "bb/kb", "tochi", "Плагин\nустановлен", "тред"), "- 2026-12-11 [bb/kb/tochi] Плагин установлен. тред");
  assert.equal(formatEntry("2026-12-11", "[x]", "a", "Готово!", "src"), "- 2026-12-11 [x/a] Готово! src");
  assert.equal(today("Asia/Singapore", new Date("2026-12-10T17:00:00Z")), "2026-12-11");
});

test("secrets are detected", () => {
  for (const text of [
    "ключ sk-" + "x".repeat(16),
    "card " + "1".repeat(16),
    "card " + Array(4).fill("1111").join(" "),
    "ghp_" + "x".repeat(24),
    "lin_api_" + "x".repeat(24),
    "AKIA" + "X".repeat(16),
    "xoxb-" + "x".repeat(12),
    "пароль: " + "x".repeat(8),
    "token " + "1".repeat(9) + ":AA" + "x".repeat(36),
    "a".repeat(10) + "Zq9" + "b".repeat(40),
  ]) assert.ok(secretReason(text), text);
  for (const text of [
    "Файлы храним не дольше 30 дней, решено 2026-10-29",
    "commit " + "abc0".repeat(10) + " pushed",
    "токен лежит в ~/tg-chief/.private/token",
    "номер +1 202 555 0100",
  ]) assert.equal(secretReason(text), null, text);
});

test("normalization drops case, punctuation, list mark and date", () => {
  assert.equal(normalize("- 2026-10-29 [A/b] Hello, World!"), "a b hello world");
  assert.ok(isDuplicate("- 2026-10-29 [project/demo] Файлы храним не дольше 30 дней. Обсуждение в чате.", "", "файлы храним не дольше 30 дней"));
  assert.ok(!isDuplicate("- 2026-10-29 [x/y] короткая", "", "короткая"));
});

test("log writes one line, then answers duplicate", async () => {
  const root = kb();
  const first = await logNote(root, INBOX, note("Плагин kb-memory установлен"), "2026-12-11");
  assert.equal(first.status, "written");
  const file = join(root, INBOX, "tochi.md");
  assert.equal(readFileSync(file, "utf8"), "- 2026-12-11 [bb/test/tochi] Плагин kb-memory установлен. тред DEMO-1\n");
  const again = await logNote(root, INBOX, note("плагин KB-memory установлен!"), "2026-12-12");
  assert.equal(again.status, "duplicate");
  assert.equal(readFileSync(file, "utf8").split("\n").length, 2);
  assert.ok(!existsSync(join(root, INBOX, ".kb-log.lock")));
});

test("a fact already in decisions-log.md is a duplicate", async () => {
  const root = kb();
  const out = await logNote(root, INBOX, { ...note("Файлы храним не дольше 30 дней"), agent: "demo" }, "2026-12-11");
  assert.equal(out.status, "duplicate");
  assert.ok(!existsSync(join(root, INBOX, "demo.md")));
});

test("secrets and bad agents are refused without writing", async () => {
  const root = kb();
  const out = await logNote(root, INBOX, note("ключ sk-" + "x".repeat(16)), "2026-12-11");
  assert.equal(out.status, "refused");
  assert.match((out as { reason: string }).reason, /secret/);
  assert.equal((await logNote(root, INBOX, note("16 цифр " + "1".repeat(16)), "2026-12-11")).status, "refused");
  assert.equal((await logNote(root, INBOX, { ...note("ok text here"), agent: "../etc" }, "2026-12-11")).status, "refused");
  assert.ok(!existsSync(join(root, INBOX, "tochi.md")));
});

test("parallel writers all land, one line each", async () => {
  const root = kb();
  await Promise.all(Array.from({ length: 10 }, (_, i) => logNote(root, INBOX, note(`параллельная запись номер ${i} готова`), "2026-12-11")));
  const lines = readFileSync(join(root, INBOX, "tochi.md"), "utf8").trim().split("\n");
  assert.equal(lines.length, 10);
});

test("a stale lock is taken over", async () => {
  const root = mkdtempSync(join(tmpdir(), "kb-lock-"));
  const lock = join(root, "l.lock");
  writeFileSync(lock, "1");
  const { utimesSync } = await import("node:fs");
  utimesSync(lock, new Date(0), new Date(0));
  assert.equal(await withLock(lock, async () => "ran"), "ran");
  assert.ok(!existsSync(lock));
});
