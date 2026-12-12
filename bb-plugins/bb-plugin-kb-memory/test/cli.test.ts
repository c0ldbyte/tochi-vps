import assert from "node:assert/strict";
import { test } from "node:test";
import { parseArgs } from "../src/cli.ts";

test("flags take the next value, the rest are words", () => {
  assert.deepEqual(parseArgs(["log", "--agent", "tochi", "Плагин", "готов", "--topic", "bb"]), {
    command: "log",
    words: ["Плагин", "готов"],
    flags: { agent: "tochi", topic: "bb" },
  });
  assert.deepEqual(parseArgs(["search", "Example", "--limit", "5"]), { command: "search", words: ["Example"], flags: { limit: "5" } });
  assert.deepEqual(parseArgs([]), { command: "", words: [], flags: {} });
});
