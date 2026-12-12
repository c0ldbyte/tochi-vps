import assert from "node:assert/strict";
import { test } from "node:test";
import { report } from "../src/report.ts";

test("report: per agent and kind, subtotal, total against the limit", () => {
  const out = report("2026-12-11 (SG)", [
    { slug: "tochi", kind: "desk-turn", turns: 2, input: 1000, cacheRead: 50000, cacheWrite: 200, output: 30 },
    { slug: "tochi", kind: "worker-turn", turns: 1, input: 500, cacheRead: 0, cacheWrite: 0, output: 10 },
    { slug: "money", kind: "desk-turn", turns: 1, input: 100, cacheRead: 0, cacheWrite: 0, output: 1 },
  ], 3_000_000);
  const lines = out.split("\n");
  assert.equal(lines[0], "2026-12-11 (SG)");
  assert.match(out, /tochi\s+all\s+3\s+1,500\s+200\s+40\s+1,740\s+50,000/);
  assert.match(out, /TOTAL\s+4\s+1,600\s+200\s+41\s+1,841\s+50,000/);
  assert.ok(out.indexOf("tochi") < out.indexOf("money"), "bigger agent first");
  assert.match(out, /1,841 \/ limit 3,000,000 \(0\.1% of limit\)/);
  assert.equal(report("t", [], 1), "t\nno token lines yet");
});
