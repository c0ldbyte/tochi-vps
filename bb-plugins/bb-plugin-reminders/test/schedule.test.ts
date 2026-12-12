import assert from "node:assert/strict";
import { test } from "node:test";
import { formatAt, nextCron, parseAt, parseDuration, plan, zonedToUtc } from "../src/schedule.ts";

const SG = "Asia/Singapore"; // UTC+8, no DST
const EAT = "Africa/Nairobi"; // UTC+3
// 2026-12-11 10:00 SG = 02:00 UTC
const NOW = Date.UTC(2026, 11, 11, 2, 0, 0);

test("--in: units and combinations", () => {
  assert.equal(parseDuration("2m"), 120_000);
  assert.equal(parseDuration("1h30m"), 90 * 60_000);
  assert.equal(parseDuration("90s"), 90_000);
  assert.equal(parseDuration("2d"), 2 * 86_400_000);
  assert.throws(() => parseDuration("2"), /длительность/);
  assert.throws(() => parseDuration("0m"), /больше нуля/);
  assert.throws(() => parseDuration("soon"), /длительность/);
  const planned = plan({ in: "2m" }, NOW);
  assert.deepEqual(planned, { kind: "once", spec: "in 2m", tz: process.env.TZ || "UTC", nextAt: NOW + 120_000 });
});

test("--at HH:MM: later today in SG, tomorrow if already past", () => {
  assert.equal(parseAt("10:30", SG, NOW), Date.UTC(2026, 11, 11, 2, 30));
  assert.equal(parseAt("09:00", SG, NOW), Date.UTC(2026, 11, 12, 1, 0));
  assert.equal(parseAt("10:00", SG, NOW), Date.UTC(2026, 11, 12, 2, 0), "exactly now counts as past");
  assert.equal(formatAt(parseAt("09:00", SG, NOW), SG), "2026-12-12 09:00 (Asia/Singapore)");
});

test("--at HH:MM with --tz Africa/Nairobi", () => {
  // now is 05:00 EAT
  assert.equal(plan({ at: "06:15", tz: EAT }, NOW).nextAt, Date.UTC(2026, 11, 11, 3, 15));
  assert.equal(plan({ at: "04:00", tz: EAT }, NOW).nextAt, Date.UTC(2026, 11, 12, 1, 0));
});

test("--at HH:MM near midnight rolls the date in the zone, not in UTC", () => {
  const lateSg = Date.UTC(2026, 11, 11, 15, 50); // 23:50 SG
  assert.equal(parseAt("00:10", SG, lateSg), Date.UTC(2026, 11, 11, 16, 10)); // 00:10 SG on the 12th
});

test("--at ISO: local in tz, explicit offset or Z as is, past rejected", () => {
  assert.equal(parseAt("2026-12-12T09:00", SG, NOW), Date.UTC(2026, 11, 12, 1, 0));
  assert.equal(parseAt("2026-12-12 09:00", EAT, NOW), Date.UTC(2026, 11, 12, 6, 0));
  assert.equal(parseAt("2026-12-12T09:00+03:00", SG, NOW), Date.UTC(2026, 11, 12, 6, 0));
  assert.equal(parseAt("2026-12-12T09:00:00Z", SG, NOW), Date.UTC(2026, 11, 12, 9, 0));
  assert.throws(() => parseAt("2026-12-10T09:00", SG, NOW), /прошло/);
  assert.throws(() => parseAt("25:00", SG, NOW), /нет такого/);
  assert.throws(() => parseAt("tomorrow", SG, NOW), /не понял/);
});

test("zonedToUtc handles a DST zone on both sides of the switch", () => {
  const berlin = "Europe/Berlin";
  assert.equal(zonedToUtc(2026, 1, 15, 12, 0, 0, berlin), Date.UTC(2026, 0, 15, 11, 0)); // CET
  assert.equal(zonedToUtc(2026, 7, 15, 12, 0, 0, berlin), Date.UTC(2026, 6, 15, 10, 0)); // CEST
});

test("--cron: next time in tz, strictly after", () => {
  // 09:00 every day SG; now 10:00 SG → tomorrow 09:00 SG
  assert.equal(nextCron("0 9 * * *", SG, NOW), Date.UTC(2026, 11, 12, 1, 0));
  // same expression in EAT: 09:00 EAT today = 06:00 UTC, still ahead
  assert.equal(nextCron("0 9 * * *", EAT, NOW), Date.UTC(2026, 11, 11, 6, 0));
  // exactly at a match → the following one
  assert.equal(nextCron("0 10 * * *", SG, NOW), Date.UTC(2026, 11, 12, 2, 0));
  const planned = plan({ cron: "*/15 * * * *" }, NOW);
  assert.equal(planned.kind, "cron");
  assert.equal(planned.nextAt, NOW + 15 * 60_000);
  assert.throws(() => nextCron("0 0 9 * * *", SG, NOW), /5 полей/);
  assert.throws(() => nextCron("99 9 * * *", SG, NOW), /cron/);
});

test("plan: exactly one of at/in/cron, valid tz", () => {
  assert.throws(() => plan({}, NOW), /ровно одно/);
  assert.throws(() => plan({ at: "10:30", in: "2m" }, NOW), /ровно одно/);
  assert.throws(() => plan({ in: "2m", tz: "Mars/Olympus" }, NOW), /часовой пояс/);
  assert.equal(plan({ in: "2m" }, NOW, EAT).tz, EAT, "default tz comes from settings");
});
