import { mkdtempSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";
import Database from "better-sqlite3";
import { MIGRATIONS, createStore } from "../src/store.ts";

export const SG = "Asia/Singapore";

export const tempDir = () => mkdtempSync(join(tmpdir(), "token-budget-"));

/** Opens the same file each time: a new handle + store stands in for a plugin restart. */
export function openStore(path: string) {
  const db = new Database(path);
  db.exec("CREATE TABLE IF NOT EXISTS _m (id INTEGER PRIMARY KEY)");
  MIGRATIONS.forEach((sql, id) => {
    if (!db.prepare("SELECT 1 FROM _m WHERE id = ?").get(id)) {
      db.exec(sql);
      db.prepare("INSERT INTO _m (id) VALUES (?)").run(id);
    }
  });
  return { db, store: createStore(db) };
}

export const line = (fields: Record<string, unknown>) => JSON.stringify(fields) + "\n";
export const turn = (at: string, slug: string, kind: string, input: number, cacheWrite = 0, output = 0, cacheRead = 0) =>
  line({ at, slug, kind, cacheRead, cacheWrite, input, output });
