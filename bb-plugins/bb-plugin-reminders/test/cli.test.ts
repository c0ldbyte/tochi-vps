import assert from "node:assert/strict";
import { test } from "node:test";
import { parseArgs } from "../src/cli.ts";

test("add: text words, flags in any order, --flag=value", () => {
  assert.deepEqual(parseArgs(["add", "Позвонить маме", "--in", "2m"]), { name: "add", text: "Позвонить маме", when: { in: "2m" } });
  assert.deepEqual(parseArgs(["add", "--at", "09:00", "--tz", "Africa/Nairobi", "встать", "пораньше"]),
    { name: "add", text: "встать пораньше", when: { at: "09:00", tz: "Africa/Nairobi" } });
  assert.deepEqual(parseArgs(["add", "отчёт", "--cron=0 9 * * 1-5"]), { name: "add", text: "отчёт", when: { cron: "0 9 * * 1-5" } });
  assert.throws(() => parseArgs(["add", "--in", "2m"]), /текст/);
  assert.throws(() => parseArgs(["add", "x", "--in"]), /значение/);
});

test("list and cancel", () => {
  assert.deepEqual(parseArgs(["list"]), { name: "list", all: false });
  assert.deepEqual(parseArgs(["list", "--all"]), { name: "list", all: true });
  assert.deepEqual(parseArgs(["cancel", "7"]), { name: "cancel", id: 7 });
  assert.throws(() => parseArgs(["cancel", "x"]), /id/);
  assert.throws(() => parseArgs(["nope"]), /bb remind add/);
});
