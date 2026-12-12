import assert from "node:assert/strict";
import { test } from "node:test";
import { billable, dayOf, lastDays, parseLine } from "../src/agg.ts";
import { SG } from "./helpers.ts";

test("SG day boundary is 16:00 UTC", () => {
  assert.equal(dayOf(Date.parse("2026-12-10T15:59:59Z"), SG), "2026-12-10");
  assert.equal(dayOf(Date.parse("2026-12-10T16:00:00Z"), SG), "2026-12-11");
  assert.equal(dayOf(Date.parse("2026-12-10T20:00:00Z"), "Africa/Nairobi"), "2026-12-10");
});

test("lastDays: 7 distinct days, today first", () => {
  const days = lastDays(Date.parse("2026-12-11T03:00:00Z"), 7, SG);
  assert.deepEqual(days, ["2026-12-11", "2026-12-10", "2026-12-09", "2026-12-08", "2026-12-07", "2026-12-06", "2026-12-05"]);
});

test("parseLine keeps token lines and skips the rest", () => {
  const row = parseLine(JSON.stringify({ at: "2026-12-10T16:34:23Z", slug: "tochi", kind: "worker-turn", cacheRead: 5, cacheWrite: 2, input: 10, output: 3 }), SG);
  assert.deepEqual(row, { day: "2026-12-11", slug: "tochi", kind: "worker-turn", input: 10, cacheRead: 5, cacheWrite: 2, output: 3 });
  assert.equal(billable(row!), 15);
  assert.equal(parseLine(JSON.stringify({ at: "2026-12-10T16:03:32Z", slug: "tochi", kind: "desk-turn", usage: "none" }), SG), null);
  assert.equal(parseLine(JSON.stringify({ at: "2026-12-10T16:03:32Z", slug: "tochi", kind: "context", usedTokens: 5 }), SG), null);
  assert.equal(parseLine("{broken", SG), null);
  assert.equal(parseLine(JSON.stringify({ slug: "x", kind: "desk-turn", input: 1 }), SG), null);
});
