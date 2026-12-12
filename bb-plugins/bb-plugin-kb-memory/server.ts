// kb-memory: cheap access to the shared knowledge base ~/kb for agents and people.
//
// Tools kb_search / kb_log for every agent session, and `bb kb search|log|stats`.
// Search returns matching lines only, never whole files. Log appends one line
// in the HOWTO-WRITE format to <kb>/inbox/agents/<agent>.md; existing kb files
// are only read.

import { homedir } from "node:os";
import { join } from "node:path";
import type { BbPluginApi } from "@get-bb/plugin-sdk";
import { z } from "zod";
import { USAGE, parseArgs } from "./src/cli.ts";
import { logNote, today, type LogInput, type LogResult } from "./src/log.ts";
import { MAX_LIMIT, formatHits, search } from "./src/search.ts";
import { stats } from "./src/stats.ts";

const TOOLS = ["kb_search", "kb_log"];
const errorText = (error: unknown) => (error instanceof Error ? error.message : String(error));

const SEARCH_INSTRUCTIONS =
  "Shared memory lives in ~/kb. " +
  "Look facts up with kb_search instead of rg/cat; it returns path:line:text. " +
  "Read a found file only around the line you need.";
const LOG_INSTRUCTIONS =
  "Record a new decision or fact with kb_log right after it happens (one line, absolute facts, no secrets: " +
  "write the path of the file that holds a secret instead). A 'duplicate' answer means it is already recorded.";

function describe(result: LogResult): { ok: boolean; text: string } {
  if (result.status === "written") return { ok: true, text: `written to ${result.file}:\n${result.line}` };
  if (result.status === "duplicate") return { ok: true, text: `duplicate: already in ${result.file}, nothing written` };
  return { ok: false, text: `refused: ${result.reason}` };
}

export default async function plugin(bb: BbPluginApi) {
  const settings = bb.settings.define({
    kbRoot: { type: "string", label: "Knowledge base root", default: join(homedir(), "kb") },
    inboxDir: { type: "string", label: "Agent inbox directory (relative to the root)", default: "inbox/agents" },
    timezone: { type: "string", label: "Timezone for entry dates", default: process.env.TZ || "UTC" },
  });
  const config = await settings.get();

  async function runSearch(query: string, limit?: number): Promise<{ ok: boolean; text: string }> {
    try {
      const hits = await search(config.kbRoot, query, limit);
      return { ok: true, text: hits.length ? formatHits(hits) : "no matches" };
    } catch (error) {
      bb.log.warn(`kb search failed: ${errorText(error)}`);
      return { ok: false, text: `search failed: ${errorText(error)}` };
    }
  }

  async function runLog(input: LogInput): Promise<{ ok: boolean; text: string }> {
    try {
      return describe(await logNote(config.kbRoot, config.inboxDir, input, today(config.timezone)));
    } catch (error) {
      bb.log.warn(`kb log failed: ${errorText(error)}`);
      return { ok: false, text: `log failed: ${errorText(error)}` };
    }
  }

  const asTool = (out: { ok: boolean; text: string }) =>
    out.ok ? out.text : { content: [{ type: "text" as const, text: out.text }], isError: true };

  bb.agents.registerTool({
    name: "kb_search",
    description:
      `Search the shared knowledge base ~/kb (Markdown). All words must occur in a line, case-insensitive. ` +
      `Returns up to ${MAX_LIMIT} matching lines as path:line:text (300 chars max each), never whole files.`,
    instructions: SEARCH_INSTRUCTIONS,
    presentation: { label: { pending: "Searching kb", completed: "Searched kb" } },
    parameters: z.object({
      query: z.string().min(1).describe("Words to find, e.g. 'Example договор'"),
      limit: z.number().int().min(1).max(MAX_LIMIT).optional().describe(`Max lines, default 10, up to ${MAX_LIMIT}`),
    }),
    execute: async ({ query, limit }) => asTool(await runSearch(query, limit)),
  });

  bb.agents.registerTool({
    name: "kb_log",
    description:
      "Append one note to the shared knowledge base: '- YYYY-MM-DD [topic/agent] text. source' into ~/kb/inbox/agents/<agent>.md. " +
      "Refuses secrets; answers 'duplicate' when decisions-log.md or the inbox already has it.",
    instructions: LOG_INSTRUCTIONS,
    presentation: { label: { pending: "Writing to kb", completed: "Wrote to kb" } },
    parameters: z.object({
      agent: z.string().min(1).describe("Your agent slug, e.g. tochi"),
      topic: z.string().min(1).describe("Short topic, e.g. project/launch"),
      text: z.string().min(1).describe("What was decided or learned, and why. One line."),
      source: z.string().min(1).describe("Where it comes from: thread, message, file, issue"),
    }),
    execute: async (input) => asTool(await runLog(input)),
  });

  bb.agents.configure(() => ({ tools: TOOLS, skills: [] }));

  bb.cli.register({
    name: "kb",
    summary: "Search and append to the shared knowledge base ~/kb",
    commands: [
      { name: "search", summary: "Matching lines from ~/kb", usage: "bb kb search <words…> [--limit N]" },
      { name: "log", summary: "Append one note to the agent inbox", usage: "bb kb log --agent <slug> --topic <topic> --source <source> <text…>" },
      { name: "stats", summary: "Size of the kb and the agent inbox", usage: "bb kb stats" },
    ],
    async run(argv) {
      const { command, words, flags } = parseArgs(argv);
      let out: { ok: boolean; text: string } | null = null;
      if (command === "search" && words.length) {
        out = await runSearch(words.join(" "), flags.limit ? Number(flags.limit) : undefined);
      } else if (command === "log" && words.length) {
        out = await runLog({ agent: flags.agent ?? "", topic: flags.topic ?? "", source: flags.source ?? "", text: words.join(" ") });
      } else if (command === "stats") {
        out = await stats(config.kbRoot, config.inboxDir).then(
          (text) => ({ ok: true, text }),
          (error) => ({ ok: false, text: `stats failed: ${errorText(error)}` }),
        );
      }
      if (!out) return { exitCode: 1, stderr: `Usage:\n${USAGE}` };
      return out.ok ? { exitCode: 0, stdout: out.text } : { exitCode: 1, stderr: out.text };
    },
  });
}
