// Markdown → Telegram entities. Port of tg-chief/formatting.py (same behavior):
// HTML is never interpreted, offsets are UTF-16 code units, unsafe links stay literal.

export type Entity = {
  type: string;
  offset: number;
  length: number;
  url?: string;
  language?: string;
};
export type Part = { text: string; entities: Entity[] };

const MAX_DEPTH = 8;

/** UTF-16 length: what Telegram counts offsets and limits in. */
export function units(text: string): number {
  return text.length;
}

const isSpace = (char: string) => /\s/u.test(char);
const isAlnum = (char: string) => /[\p{L}\p{N}]/u.test(char);

function closingMarker(source: string, marker: string, start: number): number {
  while (true) {
    const end = source.indexOf(marker, start);
    if (end < 0) return -1;
    let back = end - 1;
    while (back >= 0 && source[back] === "\\") back--;
    if ((end - 1 - back) % 2 === 0) return end;
    start = end + marker.length;
  }
}

function linkAt(source: string): [string, string, number] | null {
  const prefix = /^\[([^\]\n]+)\]\(/.exec(source);
  if (!prefix) return null;
  let depth = 1;
  let end = prefix[0].length;
  let url = "";
  while (end < source.length) {
    const char = source[end];
    if (isSpace(char)) return null;
    if (char === "\\" && end + 1 < source.length && "()\\".includes(source[end + 1])) {
      url += source[end + 1];
      end += 2;
      continue;
    }
    if (char === "(") depth++;
    else if (char === ")") {
      depth--;
      if (depth === 0) {
        const safe = url.startsWith("https://") || url.startsWith("http://");
        return safe ? [prefix[1], url, end + 1] : null;
      }
    }
    url += char;
    end++;
  }
  return null;
}

const INLINE_MARKERS: [string, string][] = [
  ["**", "bold"], ["__", "bold"], ["~~", "strikethrough"], ["||", "spoiler"],
  ["`", "code"], ["*", "italic"], ["_", "italic"],
];
const ESCAPABLE = "\\*_~|`[]()#>!";
const hasCode = (entities: Entity[]) => entities.some((e) => e.type === "code" || e.type === "pre");

function inline(source: string, depth = 0): [string, Entity[]] {
  let text = "";
  const entities: Entity[] = [];

  function append(value: string, children: Entity[] = [], kind?: string, extra: Partial<Entity> = {}) {
    const offset = units(text);
    for (const e of children) entities.push({ ...e, offset: e.offset + offset });
    if (kind && value && !hasCode(children)) {
      entities.push({ type: kind, offset, length: units(value), ...extra });
    }
    text += value;
  }

  let i = 0;
  outer: while (i < source.length) {
    if (source[i] === "\\" && i + 1 < source.length && ESCAPABLE.includes(source[i + 1])) {
      append(source[i + 1]);
      i += 2;
      continue;
    }
    const link = source[i] === "[" ? linkAt(source.slice(i)) : null;
    if (link && depth < MAX_DEPTH) {
      const [label, children] = inline(link[0], depth + 1);
      append(label, children, "text_link", { url: link[1] });
      i += link[2];
      continue;
    }
    for (const [marker, kind] of INLINE_MARKERS) {
      if (depth >= MAX_DEPTH || !source.startsWith(marker, i)) continue;
      // Names like foo_bar_baz and paths stay literal.
      if (marker === "_" && i > 0 && isAlnum(source[i - 1])) continue;
      const end = closingMarker(source, marker, i + marker.length);
      if (end <= i + marker.length) continue;
      const value = source.slice(i + marker.length, end);
      if (isSpace(value[0]) || isSpace(value[value.length - 1])) continue;
      const [rendered, children] = kind === "code" ? [value, []] : inline(value, depth + 1);
      append(rendered, children, kind);
      i = end + marker.length;
      continue outer;
    }
    append(source[i]);
    i++;
  }
  return [text, entities];
}

function splitLines(source: string): string[] {
  return source.match(/[^\n]*\n|[^\n]+$/g) ?? [];
}

const BLOCK_START = /^(?:#{1,6}\s|> ?|\s*[-*] |\s*```)/;
const isQuoteLine = (line: string) => line.startsWith("> ") || line.trimEnd() === ">";

/** Headings, lists, quotes, fenced code and inline markup. */
export function render(source: string): [string, Entity[]] {
  let output = "";
  const entities: Entity[] = [];
  const lines = splitLines(source);
  let i = 0;
  while (i < lines.length) {
    let raw = lines[i];
    const fence = /^\s*```([\w+-]*)\s*\n?$/.exec(raw);
    if (fence) {
      let end = i + 1;
      while (end < lines.length && !/^\s*```\s*\n?$/.test(lines[end])) end++;
      if (end < lines.length) {
        const value = lines.slice(i + 1, end).join("");
        if (value) {
          entities.push({ type: "pre", offset: units(output), length: units(value), language: fence[1] });
        }
        output += value;
        i = end + 1;
        continue;
      }
    }
    let kind: string | undefined;
    if (/^#{1,6}\s+/.test(raw)) {
      raw = raw.replace(/^#{1,6}\s+/, "");
      kind = "bold";
    } else if (isQuoteLine(raw)) {
      const quoted: string[] = [];
      while (i < lines.length && isQuoteLine(lines[i])) {
        quoted.push(lines[i].replace(/^> ?/, ""));
        i++;
      }
      raw = quoted.join("");
      kind = "blockquote";
      i--;
    } else {
      raw = raw.replace(/^(\s*)[-*] /, "$1• ");
      // Soft line breaks inside a paragraph must not break **emphasis**.
      while (raw.trim() && i + 1 < lines.length && lines[i + 1].trim() && !BLOCK_START.test(lines[i + 1])) {
        i++;
        raw += lines[i];
      }
    }
    const [value, children] = inline(raw);
    const offset = units(output);
    for (const e of children) entities.push({ ...e, offset: e.offset + offset });
    const length = units(value.replace(/[\r\n]+$/, ""));
    if (kind && length && !hasCode(children)) {
      const duplicate = children.some((e) => e.offset === 0 && e.length === length && e.type === kind);
      if (!duplicate) entities.push({ type: kind, offset, length });
    }
    output += value;
    i++;
  }
  return [output, entities];
}

/** Splits rendered text into Telegram-sized parts, clipping entities at UTF-16 boundaries. */
export function parts(source: string, limit = 4000, formatted = true): Part[] {
  const [text, entities] = formatted ? render(source) : [source, [] as Entity[]];
  if (!hasVisibleText(text)) return [];
  const chars = Array.from(text); // code points: never split a surrogate pair
  const result: Part[] = [];
  let start = 0;
  let offset = 0;
  while (start < chars.length) {
    let end = start;
    let length = 0;
    while (end < chars.length && length + chars[end].length <= limit) {
      length += chars[end].length;
      end++;
    }
    if (end < chars.length) {
      const newline = chars.lastIndexOf("\n", end - 1);
      if (newline > start) {
        const upToNewline = chars.slice(start, newline + 1).join("");
        if (units(upToNewline) >= Math.floor(limit / 2)) {
          end = newline + 1;
          length = units(upToNewline);
        }
      }
    }
    const clipped: Entity[] = [];
    for (const entity of entities) {
      const lo = Math.max(offset, entity.offset);
      const hi = Math.min(offset + length, entity.offset + entity.length);
      if (hi > lo) clipped.push({ ...entity, offset: lo - offset, length: hi - lo });
    }
    clipped.sort((a, b) => a.offset - b.offset || b.length - a.length);
    result.push({ text: chars.slice(start, end).join(""), entities: clipped });
    start = end;
    offset += length;
  }
  return result;
}

// ---- Control markers on the assistant's last line (port of actions.py / tglib.strip_ack) ----

export type MarkerSpec =
  | { kind: "choices"; options: string[] }
  | { kind: "confirm"; action: string };

const ACK_ONLY = /^\s*\[\[ack(?::[a-z0-9_-]+)?\]\]\s*$/i;
const QUIET_LINE = /^[ \t]*\[\[(?:ack(?::[a-z0-9_-]+)?|silent)\]\][ \t]*\r?$/gim;
const MARKER = /^\[\[(choices|confirm)\s*:\s*([\s\S]*?)\]\]$/i;
const EMPTY_ACTION = /^\[\[(?:choices(?:[ \t]*:[ \t|]*)?|confirm(?:[ \t]*:[ \t]*)?)\]\]$/i;
const MAX_OPTIONS = 4;
const OPTION_LIMIT = 60;
const CONFIRM_LIMIT = 1000;

/** `[[ack]]` / `[[ack:code]]` as the entire answer: deliver nothing. */
export function isAckOnly(text: string): boolean {
  return ACK_ONLY.test(text);
}

export function stripQuietMarkers(text: string): string {
  const clean = text.replace(QUIET_LINE, "");
  if (clean === text) return text;
  return clean.replace(/\n{3,}/g, "\n\n").trim();
}

export const hasVisibleText = (text: string): boolean => /[^\s\p{Cf}]/u.test(text);
export const ACTION_PROMPT = "Выбери вариант кнопкой ниже.";

/** Returns [text without marker, spec]. Only a bare last line counts; anything else stays text. */
export function parseMarker(text: string): [string, MarkerSpec | null] {
  const stripped = text.trimEnd();
  const start = stripped.lastIndexOf("[[");
  if (start < 0 || !stripped.endsWith("]]") || (start > 0 && stripped[start - 1] !== "\n")) return [text, null];
  const match = MARKER.exec(stripped.slice(start));
  if (!match) return [text, null];
  const kind = match[1].toLowerCase();
  let body = match[2].trim();
  const clean = stripped.slice(0, start).trimEnd();
  if (kind === "choices") {
    const options = body.split("|").map((o) => o.trim()).filter(Boolean).map((o) => o.slice(0, OPTION_LIMIT));
    if (options.length === 0) return [text, null];
    return [clean, { kind: "choices", options: options.slice(0, MAX_OPTIONS) }];
  }
  if (!body) return [text, null];
  if (body.length > CONFIRM_LIMIT) body = body.slice(0, CONFIRM_LIMIT - 1).trimEnd() + "…";
  return [clean, { kind: "confirm", action: body }];
}

/** What the reader sees. A confirmation always shows the action; groups get options as text. */
export function visibleText(clean: string, spec: MarkerSpec | null, isPrivate: boolean): string {
  if (spec?.kind === "confirm") {
    const action = `${clean}\n\n**Подтвердить:** ${spec.action}`.trim();
    return isPrivate ? `${action}\n\nНажми «Да» или «Нет».` : action;
  }
  if (spec && !isPrivate) return `${clean}\n\nВарианты: ${spec.options.join(" / ")}`.trim();
  if (spec && !hasVisibleText(clean)) return ACTION_PROMPT;
  return EMPTY_ACTION.test(clean.trim()) ? "" : clean;
}
