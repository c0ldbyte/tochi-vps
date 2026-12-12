"""Небольшой Markdown → Telegram entities. HTML никогда не интерпретируется."""
import re
from urllib.parse import quote


def units(text):
    return len(text.encode("utf-16-le")) // 2


def closing_marker(source, marker, start):
    while True:
        end = source.find(marker, start)
        if end < 0:
            return -1
        back = end - 1
        while back >= 0 and source[back] == "\\":
            back -= 1
        if (end - 1 - back) % 2 == 0:
            return end
        start = end + len(marker)


def link_at(source):
    prefix = re.match(r"\[([^\]\n]+)\]\(", source)
    if not prefix:
        return None
    start = prefix.end()
    depth, end = 1, start
    url = []
    while end < len(source):
        char = source[end]
        if char.isspace():
            return None
        if char == "\\" and end + 1 < len(source) and source[end + 1] in "()\\":
            url.append(source[end + 1]); end += 2; continue
        if char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                value = "".join(url)
                return (prefix[1], value, end + 1) if value.startswith(("https://", "http://")) else None
        url.append(char); end += 1
    return None


def inline(source, depth=0):
    text, entities, position = [], [], 0

    def append(value, children=(), kind=None, **extra):
        nonlocal position
        offset = position
        entities.extend({**e, "offset": e["offset"] + offset} for e in children)
        if kind and value and not any(e["type"] in ("code", "pre") for e in children):
            entities.append({"type": kind, "offset": offset, "length": units(value), **extra})
        text.append(value)
        position += units(value)

    i = 0
    while i < len(source):
        if source[i] == "\\" and i + 1 < len(source) and source[i + 1] in r"\*_~|`[]()#>!":
            append(source[i + 1]); i += 2; continue
        link = link_at(source[i:]) if source[i] == "[" else None
        if link and depth < 8:
            label, children = inline(link[0], depth + 1)
            append(label, children, "text_link", url=link[1])
            i += link[2]; continue
        matched = False
        for marker, kind in [("**", "bold"), ("__", "bold"), ("~~", "strikethrough"),
                             ("||", "spoiler"), ("`", "code"), ("*", "italic"), ("_", "italic")]:
            if depth >= 8 or not source.startswith(marker, i):
                continue
            # Имена вроде foo_bar_baz и пути остаются буквальными.
            if marker == "_" and i and source[i - 1].isalnum():
                continue
            end = closing_marker(source, marker, i + len(marker))
            if end <= i + len(marker):
                continue
            value = source[i + len(marker):end]
            if value[0].isspace() or value[-1].isspace():
                continue
            rendered, children = (value, []) if kind == "code" else inline(value, depth + 1)
            append(rendered, children, kind)
            i = end + len(marker); matched = True; break
        if not matched:
            append(source[i]); i += 1
    return "".join(text), entities


def render(source):
    """Заголовки, списки, цитаты, fenced code и inline-разметка."""
    output, entities = "", []
    lines = source.splitlines(keepends=True)
    i = 0
    while i < len(lines):
        raw = lines[i]
        fence = re.fullmatch(r"\s*```([\w+-]*)\s*\n?", raw)
        if fence:
            end = i + 1
            while end < len(lines) and not re.fullmatch(r"\s*```\s*\n?", lines[end]):
                end += 1
            if end < len(lines):
                value = "".join(lines[i + 1:end])
                if value:
                    entities.append({"type": "pre", "offset": units(output),
                                     "length": units(value), "language": fence[1]})
                output += value
                i = end + 1
                continue
        kind = None
        if re.match(r"^#{1,6}\s+", raw):
            raw = re.sub(r"^#{1,6}\s+", "", raw)
            kind = "bold"
        elif raw.startswith("> ") or raw.rstrip() == ">":
            quoted = []
            while i < len(lines) and (lines[i].startswith("> ") or lines[i].rstrip() == ">"):
                quoted.append(re.sub(r"^> ?", "", lines[i])); i += 1
            raw = "".join(quoted)
            kind = "blockquote"
            i -= 1
        else:
            raw = re.sub(r"^(\s*)[-*] ", r"\1• ", raw)
            # Мягкие переносы внутри абзаца не должны обрывать **выделение**.
            while (raw.strip() and i + 1 < len(lines) and lines[i + 1].strip()
                   and not re.match(r"^(?:#{1,6}\s|> ?|\s*[-*] |\s*```)", lines[i + 1])):
                i += 1
                raw += lines[i]
        value, children = inline(raw)
        offset = units(output)
        entities.extend({**e, "offset": e["offset"] + offset} for e in children)
        length = units(value.rstrip("\r\n"))
        if kind and length and not any(e["type"] in ("code", "pre") for e in children):
            if not any(e["offset"] == 0 and e["length"] == length and e["type"] == kind for e in children):
                entities.append({"type": kind, "offset": offset, "length": length})
        output += value
        i += 1
    return output or "(пустой ответ)", entities


def parts(source, limit=4000, formatted=True):
    """Делит уже отрендеренный текст и обрезает entities по UTF-16 границам."""
    text, entities = render(source) if formatted else (source or "(пустой ответ)", [])
    result = []
    start = 0
    offset = 0
    while start < len(text):
        end, length = start, 0
        while end < len(text) and length + units(text[end]) <= limit:
            length += units(text[end]); end += 1
        if end < len(text):
            newline = text.rfind("\n", start, end)
            if newline > start and units(text[start:newline + 1]) >= limit // 2:
                end = newline + 1
                length = units(text[start:end])
        clipped = []
        for entity in entities:
            lo = max(offset, entity["offset"])
            hi = min(offset + length, entity["offset"] + entity["length"])
            if hi > lo:
                clipped.append({**entity, "offset": lo - offset, "length": hi - lo})
        result.append({"text": text[start:end], "entities": sorted(clipped, key=lambda e: (e["offset"], -e["length"]))})
        start, offset = end, offset + length
    return result


def thread_links(source, base_url):
    if not base_url:
        return source

    def replace(match):
        environment, thread = match[2], match[3]
        url = base_url.rstrip('/') + '/' + quote(environment, safe='') + '/' + quote(thread, safe='')
        return '[' + match[1] + '](' + url + ')'

    source = re.sub(r'\[([^\]\n]+)\]\(<?t3-thread://v2/([^/\s<>]+)/([^\s<>]+?)>?\)', replace, source)
    return re.sub(r'<?t3-thread://v2/([^/\s<>]+)/([^\s<>]+)>?',
                  lambda match: replace(('unused', 'Чат исполнителя', match[1], match[2])), source)
