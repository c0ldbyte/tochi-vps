import assert from "node:assert/strict";
import { mkdtempSync, rmSync, writeFileSync } from "node:fs";
import { homedir, tmpdir } from "node:os";
import { dirname, join } from "node:path";
import { test, type TestContext } from "node:test";
import Database from "better-sqlite3";
import plugin from "../server.ts";

async function setup(t: TestContext, overrides: Record<string, unknown> = {}, onMessage?: () => void) {
  const db = new Database(":memory:");
  t.after(() => db.close());
  const defaults: Record<string, unknown> = {};
  const services = new Map<string, { start: (signal: AbortSignal) => Promise<void> }>();
  const missing: string[] = [];
  const messages: unknown[] = [];
  await plugin({
    settings: { define(schema: Record<string, { default: unknown }>) {
      for (const [key, item] of Object.entries(schema)) defaults[key] = item.default;
      return { get: () => ({ ...defaults, ...overrides }) };
    } },
    storage: {
      database: () => db,
      migrate: (_db: unknown, migrations: string[]) => migrations.forEach((sql) => db.exec(sql)),
      experimental_directory: () => dirname(String(overrides.tokenFile)),
    },
    cli: { register() {} },
    log: { info() {}, warn(reason: string) { throw new Error(reason); } },
    status: { needsConfiguration: (reason: string) => missing.push(reason) },
    events: { on() {} },
    background: { service: (name: string, service: any) => services.set(name, service) },
    sdk: { plugins: { callRpc: (params: any) => { messages.push(params); onMessage?.(); return Promise.resolve({}); } } },
  } as any);
  return { defaults, services, missing, messages, db };
}

function credentials(t: TestContext, owner = "111") {
  const dir = mkdtempSync(join(tmpdir(), "tochi-config-"));
  t.after(() => rmSync(dir, { recursive: true, force: true }));
  const tokenFile = join(dir, "token");
  const ownerIdFile = join(dir, "owner_id");
  writeFileSync(tokenFile, "123456:" + "demo".repeat(9));
  writeFileSync(ownerIdFile, owner);
  return { tokenFile, ownerIdFile };
}

test("a fresh install has portable paths and no active polling or shared chats", async (t) => {
  const { defaults, services } = await setup(t);
  assert.equal(defaults.tokenFile, join(homedir(), "tg-chief", ".private", "token"));
  assert.equal(defaults.ownerIdFile, join(homedir(), "tg-chief", ".private", "owner_id"));
  assert.equal(defaults.enabled, false);
  assert.equal(defaults.allowGroups, false);
  assert.equal(defaults.allowGuests, false);
  assert.equal(services.size, 0);
});

test("an incomplete or unsafe configuration never starts a poller", async (t) => {
  const incomplete = await setup(t, { enabled: true });
  assert.match(incomplete.missing[0], /agentSlug/);
  assert.equal(incomplete.services.size, 0);
  const group = await setup(t, { enabled: true, agentSlug: "tochi", ...credentials(t, "-123") });
  assert.match(group.missing[0], /owner_id/);
  assert.equal(group.services.size, 0);
});

test("private poller only sends owner messages to the selected agent, offline", async (t) => {
  const stop = new AbortController();
  const message = (id: number) => ({
    update_id: id, message: { from: { id }, chat: { id, type: "private" }, message_id: 1, text: "Привет" },
  });
  const calls: any[] = [];
  t.mock.method(globalThis, "fetch", async (url: string, opts: RequestInit) => {
    calls.push({ method: url.split("/").at(-1), params: JSON.parse(String(opts.body)) });
    stop.abort();
    return Response.json({ ok: true, result: [message(111), message(222)] });
  });
  const halt = new AbortController();
  const { services, db, messages } = await setup(t, { enabled: true, agentSlug: "demo", ...credentials(t) }, () => halt.abort());
  await services.get("poller")!.start(stop.signal);
  assert.deepEqual(calls[0].params.allowed_updates, ["message", "callback_query"]);
  assert.deepEqual(db.prepare("SELECT update_id FROM inbox").all(), [{ update_id: 111 }]);
  await services.get("inbox")!.start(AbortSignal.any([halt.signal, AbortSignal.timeout(5000)]));
  assert.equal(messages.length, 1);
  const rpc = messages[0] as any;
  assert.equal(rpc.method, "chat.send");
  assert.equal(rpc.input.slug, "demo");
  assert.match(rpc.input.text, /Привет/);
});
