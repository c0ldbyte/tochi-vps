// Parity with tg-chief/test_formatting.py plus the control markers.
import assert from "node:assert/strict";
import { test } from "node:test";
import { isAckOnly, parseMarker, parts, render, stripQuietMarkers, units, visibleText, type Entity } from "../src/format.ts";

const selected = (text: string, e: Entity) => text.slice(e.offset, e.offset + e.length);

test("astral offsets and nested styles", () => {
  const [text, entities] = render("🟢 **Важно: _текст_** и [задача](https://linear.app/x)");
  assert.equal(text, "🟢 Важно: текст и задача");
  assert.deepEqual(Object.fromEntries(entities.map((e) => [e.type, selected(text, e)])),
    { bold: "Важно: текст", italic: "текст", text_link: "задача" });
  assert.equal(entities.find((e) => e.type === "bold")!.offset, 3);
});

test("blocks and literal html", () => {
  const [text, entities] = render("# Итог\n\n- Готово\n> Цитата\n> Продолжение\n<script>x</script>");
  assert.equal(text, "Итог\n\n• Готово\nЦитата\nПродолжение\n<script>x</script>");
  assert.deepEqual(entities.map((e) => selected(text, e)), ["Итог", "Цитата\nПродолжение"]);
});

test("code is not interpreted", () => {
  const [text, entities] = render('```python\nx = "**не жирный**"\n```\n`a_b` и foo_bar_baz');
  assert.equal(text, 'x = "**не жирный**"\na_b и foo_bar_baz');
  assert.deepEqual(new Set(entities.map((e) => e.type)), new Set(["pre", "code"]));
});

test("unbalanced markers and unsafe links stay literal", () => {
  const source = "**незакрыто и [текст](javascript:alert) <b>HTML</b>";
  assert.deepEqual(render(source), [source, []]);
});

test("split preserves utf16 entities and every character", () => {
  const expected = "😀А\n".repeat(2100) + "конец";
  const list = parts("**" + expected + "**");
  assert.equal(list.map((p) => p.text).join(""), expected);
  assert.ok(list.length > 1);
  for (const part of list) {
    assert.ok(units(part.text) <= 4000);
    assert.ok(part.entities.length);
    for (const e of part.entities) {
      assert.ok(selected(part.text, e));
      assert.ok(e.offset + e.length <= units(part.text));
    }
  }
});

test("link can cross parts", () => {
  const list = parts("[" + "😀".repeat(70) + "](https://example.com)", 40);
  assert.equal(list.map((p) => selected(p.text, p.entities[0])).join(""), "😀".repeat(70));
});

test("plain opt out", () => {
  assert.deepEqual(parts("**буквально**", 4000, false), [{ text: "**буквально**", entities: [] }]);
});

test("balanced link and escaped delimiter", () => {
  let [text, entities] = render("[wiki](https://en.wikipedia.org/wiki/Function_(mathematics))");
  assert.equal(text, "wiki");
  assert.equal(entities[0].url, "https://en.wikipedia.org/wiki/Function_(mathematics)");
  [text, entities] = render("**a \\** b**");
  assert.equal(text, "a ** b");
  assert.equal(selected(text, entities[0]), "a ** b");
});

test("split never exceeds the limit in UTF-16 units and never cuts a surrogate pair", () => {
  const list = parts("😀".repeat(3000), 4096, false);
  for (const part of list) {
    assert.ok(units(part.text) <= 4096);
    assert.ok(!/[\uD800-\uDBFF]$/.test(part.text));
  }
  assert.equal(list.map((p) => p.text).join(""), "😀".repeat(3000));
});

test("ack: whole answer suppresses, bare line is stripped", () => {
  assert.ok(isAckOnly("[[ack]]"));
  assert.ok(isAckOnly("  [[ACK:done-1]]\n"));
  assert.ok(!isAckOnly("ok [[ack]]"));
  assert.equal(stripQuietMarkers("Готово.\n[[ack]]"), "Готово.");
  assert.equal(stripQuietMarkers("пишу [[ack]] в тексте"), "пишу [[ack]] в тексте");
  assert.equal(stripQuietMarkers("[[silent]]\r\n [[ACK:seen]] \r\n"), "");
});

test("choices marker: bare last line only, up to 4 options", () => {
  assert.deepEqual(parseMarker("Как поступим?\n[[choices: A | B | C | D | E]]"),
    ["Как поступим?", { kind: "choices", options: ["A", "B", "C", "D"] }]);
  const wrapped = "Текст\n**[[choices: A | B]]**";
  assert.deepEqual(parseMarker(wrapped), [wrapped, null]);
  const inline = "Формат: [[choices: A | B]]";
  assert.deepEqual(parseMarker(inline), [inline, null]);
  assert.deepEqual(parseMarker("x\n[[choices: | ]]"), ["x\n[[choices: | ]]", null]);
});

test("confirm marker and visible text", () => {
  const [clean, spec] = parseMarker("План готов.\n[[confirm: отправить PR в main]]");
  assert.deepEqual(spec, { kind: "confirm", action: "отправить PR в main" });
  assert.equal(visibleText(clean, spec, true), "План готов.\n\n**Подтвердить:** отправить PR в main\n\nНажми «Да» или «Нет».");
  assert.equal(visibleText("Выбор", { kind: "choices", options: ["A", "B"] }, false), "Выбор\n\nВарианты: A / B");
  assert.equal(visibleText("Выбор", { kind: "choices", options: ["A", "B"] }, true), "Выбор");
});
