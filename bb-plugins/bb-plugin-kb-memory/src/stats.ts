// Size of the knowledge base and of the agent inbox, for `bb kb stats`.

import { createReadStream, existsSync } from "node:fs";
import { readdir, stat } from "node:fs/promises";
import { join } from "node:path";
import { DECISIONS_LOG } from "./log.ts";
import { markdownFiles } from "./search.ts";

async function countLines(file: string): Promise<number> {
  let count = 0;
  for await (const chunk of createReadStream(file)) {
    for (const byte of chunk as Buffer) if (byte === 10) count++;
  }
  return count;
}

export async function stats(kbRoot: string, inboxDir: string): Promise<string> {
  const files = await markdownFiles(kbRoot);
  let bytes = 0;
  for (const file of files) bytes += (await stat(file)).size;
  const log = join(kbRoot, DECISIONS_LOG);
  const lines = [
    `kb: ${kbRoot}`,
    `markdown files: ${files.length}, ${(bytes / 1024 / 1024).toFixed(1)} MB`,
    existsSync(log) ? `${DECISIONS_LOG}: ${await countLines(log)} lines, ${Math.round((await stat(log)).size / 1024)} KB` : `${DECISIONS_LOG}: missing`,
  ];
  const inbox = join(kbRoot, inboxDir);
  const notes = existsSync(inbox) ? (await readdir(inbox)).filter((n) => n.endsWith(".md")).sort() : [];
  lines.push(`inbox ${inboxDir}: ${notes.length} agent files`);
  for (const name of notes) lines.push(`  ${name}: ${await countLines(join(inbox, name))} lines`);
  return lines.join("\n");
}
