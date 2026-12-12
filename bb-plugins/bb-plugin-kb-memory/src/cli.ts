// Argument parsing for `bb kb search|log|stats`.

export const USAGE = [
  "bb kb search <words…> [--limit N]",
  "bb kb log --agent <slug> --topic <topic> --source <source> <text…>",
  "bb kb stats",
].join("\n");

export type Parsed = { command: string; words: string[]; flags: Record<string, string> };

/** `--name value` pairs become flags; everything else stays a word. */
export function parseArgs(argv: string[]): Parsed {
  const [command = "", ...rest] = argv;
  const words: string[] = [];
  const flags: Record<string, string> = {};
  for (let i = 0; i < rest.length; i++) {
    const arg = rest[i];
    if (arg.startsWith("--") && i + 1 < rest.length) flags[arg.slice(2)] = rest[++i];
    else words.push(arg);
  }
  return { command, words, flags };
}
