import test_support  # Install offline boundaries before application imports.
"""Кнопки DEMO-2: маркеры, срок и одноразовость, чужой id, озвучка (мок TTS), клавиатура."""
import json
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import actions

TEMP = tempfile.TemporaryDirectory()
actions.DB_PATH = Path(TEMP.name) / "actions.sqlite"  # до импорта моста: тесты не пишут в .private

import bridge  # noqa: E402
import tglib  # noqa: E402
import notify  # noqa: E402
import tglib  # noqa: E402
from test_delivery import FakeApi  # noqa: E402

bridge.PENDING_FILE = Path(TEMP.name) / 'pending.json'
tglib.CONFIG.update(status_widget_live=False, ephemeral_replies=False, rich_replies=False, rich_streaming=False)  # тесты не шлют реальные запросы

PRIVATE = {"id": tglib.OWNER_ID, "type": "private"}
LONG = "Длинный ответ мастера. " * 30


class MarkerTests(unittest.TestCase):
    def test_choices_on_last_line(self):
        text, spec = actions.parse_marker("Что делаем?\n\n[[choices: Да | Нет | Позже]]\n")
        self.assertEqual(text, "Что делаем?")
        self.assertEqual(spec, {"kind": "choices", "options": ["Да", "Нет", "Позже"]})

    def test_confirm_and_case(self):
        text, spec = actions.parse_marker("Черновик готов.\n[[CONFIRM: письмо test@example.com: «Привет»]]")
        self.assertEqual(text, "Черновик готов.")
        self.assertEqual(spec, {"kind": "confirm", "action": "письмо test@example.com: «Привет»"})

    def test_marker_not_at_end_or_inline_is_text(self):
        for source in ("Формат: [[choices: А | Б]] и дальше текст",
                       "[[choices: А | Б]]\nа потом ещё строка",
                       "Пиши так: [[choices: А | Б]]"):
            self.assertEqual(actions.parse_marker(source), (source, None))

    def test_invalid_markers_left_as_is(self):
        for source in ("x\n[[choices: | ]]", "x\n[[confirm: ]]", "x\n[[ack]]"):
            self.assertEqual(actions.parse_marker(source), (source, None))

    def test_more_than_max_options_truncated_without_raw_marker(self):
        self.assertEqual(actions.parse_marker("x\n[[choices: 1|2|3|4|5]]"),
                         ("x", {"kind": "choices", "options": ["1", "2", "3", "4"]}))

    def test_wrapped_marker_on_last_line(self):
        for source in ("Что?\n`[[choices: А | Б]]`", "Что?\n**[[choices: А | Б]]**", "Что?\n> [[choices: А | Б]]"):
            self.assertEqual(actions.parse_marker(source), ("Что?", {"kind": "choices", "options": ["А", "Б"]}))
        inline = "Пиши так: `[[choices: А | Б]]`"
        self.assertEqual(actions.parse_marker(inline), (inline, None))

    def test_choice_without_buttons_detector(self):
        self.assertTrue(actions.offers_choice_without_buttons("Два пути:\n1. Досылаем\n2. Ждём\nКакой вариант?"))
        self.assertFalse(actions.offers_choice_without_buttons("Какой вариант?\n[[choices: А | Б]]"))
        self.assertFalse(actions.offers_choice_without_buttons("Готово, всё отправлено."))
        self.assertFalse(actions.offers_choice_without_buttons("[[ack]]"))

    def test_prompt_reminds_buttons_in_private_only(self):
        with patch.dict(tglib.CONFIG, {"compact_prompt": ["reply_copy", "style", "questions", "fast_dialog"]}):
            private = bridge.build_prompt({"chat": PRIVATE, "message_id": 1}, "привет")
            group = bridge.build_prompt({"chat": {"id": -5, "type": "group", "title": "g"}, "message_id": 1}, "привет")
        self.assertIn("[[choices: Вариант 1 | Вариант 2]]", private)
        self.assertIn("[[confirm:", private)
        self.assertNotIn("[[choices:", group)

    def test_only_marker_answer(self):
        self.assertEqual(actions.parse_marker("[[choices: Да | Нет]]"), ("", {"kind": "choices", "options": ["Да", "Нет"]}))

    def test_private_plan_has_buttons_and_no_marker(self):
        msg = {"chat": PRIVATE, "message_id": 5}
        plan = bridge.delivery_plan(msg, "Запускать?\n[[choices: Да | Нет]]")
        self.assertEqual(len(plan), 1)
        data = plan[0]["data"]
        self.assertEqual(data["text"], "Запускать?")
        rows = data["reply_markup"]["inline_keyboard"]
        self.assertEqual([r[0]["text"] for r in rows], ["Да", "Нет"])
        self.assertTrue(all(len(r[0]["callback_data"].encode()) <= 64 for r in rows))

    def test_group_plan_has_no_buttons(self):
        msg = {"chat": {"id": -5, "type": "supergroup", "title": "G"}, "message_id": 5}
        plan = bridge.delivery_plan(msg, LONG + "\n[[choices: Да | Нет]]")
        self.assertTrue(all("reply_markup" not in p["data"] for p in plan))
        self.assertIn("Варианты: Да / Нет", plan[-1]["data"]["text"])
        self.assertNotIn("[[", json.dumps(plan, ensure_ascii=False))

    def test_confirm_shows_action_text(self):
        plan = bridge.delivery_plan({"chat": PRIVATE, "message_id": 5}, "Готово.\n[[confirm: письмо коллеге: «Завтра в 10»]]")
        self.assertIn("Подтвердить: письмо коллеге: «Завтра в 10»", plan[0]["data"]["text"])
        buttons = plan[0]["data"]["reply_markup"]["inline_keyboard"][0]
        self.assertEqual([b["text"] for b in buttons], ["✅ Да", "❌ Нет"])

    def test_tts_button_only_on_long_private_answers(self):
        short = bridge.delivery_plan({"chat": PRIVATE, "message_id": 5}, "Коротко.")
        self.assertNotIn("reply_markup", short[0]["data"])
        long = bridge.delivery_plan({"chat": PRIVATE, "message_id": 5}, LONG, status_id=77)
        self.assertEqual(long[0]["method"], "editMessageText")  # правка статуса несёт кнопки явно
        self.assertEqual(long[0]["data"]["reply_markup"]["inline_keyboard"][0][0]["text"], actions.TTS_LABEL)

    def test_tts_button_hidden_when_flag_off(self):
        with patch.dict(tglib.CONFIG, {'tts_button': False}):
            long = bridge.delivery_plan({"chat": PRIVATE, "message_id": 5}, LONG)
            self.assertNotIn("reply_markup", long[0]["data"])
            choices = bridge.delivery_plan({"chat": PRIVATE, "message_id": 5}, LONG + "\n[[choices: Ок]]")
            self.assertEqual([b["text"] for b in choices[-1]["data"]["reply_markup"]["inline_keyboard"][0]], ["Ок"])

    def test_buttons_only_on_last_part(self):
        plan = bridge.delivery_plan({"chat": PRIVATE, "message_id": 5}, "Я" * 6000 + "\n[[choices: Ок]]")
        self.assertEqual(["reply_markup" in p["data"] for p in plan], [False, True])

    def test_notifier_renders_choices_without_tts(self):
        plan = notify.notification_plan({"title": "Т", "text": LONG + "\n[[choices: Да | Нет]]"})
        rows = plan[-1]["data"]["reply_markup"]["inline_keyboard"]
        self.assertEqual([r[0]["text"] for r in rows], ["Да", "Нет"])
        self.assertNotIn("[[", plan[-1]["data"]["text"])


class CallbackTests(unittest.TestCase):
    def setUp(self):
        self.api = FakeApi()
        self.store = actions.Store()
        patcher = patch("tglib.call", self.api)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.started = []
        sender = patch.object(bridge, "send_button_press", lambda message, text, note: self.started.append((text, note)))
        sender.start()
        self.addCleanup(sender.stop)

    def markup(self, answer):
        plan = bridge.delivery_plan({"chat": PRIVATE, "message_id": 5}, answer)
        return plan[-1]["data"]["reply_markup"]

    def press(self, markup, row=0, col=0, user=None, chat=PRIVATE):
        data = markup["inline_keyboard"][row][col]["callback_data"]
        query = {"id": "q1", "from": {"id": user or tglib.OWNER_ID}, "data": data,
                 "message": {"message_id": 50, "chat": chat, "text": "Запускать?", "reply_markup": markup}}
        bridge.handle_callback(query)
        return self.api.of("answerCallbackQuery")[-1]

    def test_choice_once(self):
        markup = self.markup("Запускать?\n[[choices: Да | Нет]]")
        answer = self.press(markup, row=1)
        self.assertEqual(answer["text"], "Передал мастеру")
        self.assertEqual(self.started, [("Нет", "[нажата кнопка «Нет» под твоим сообщением]")])
        edited = self.api.of("editMessageReplyMarkup")[-1]["reply_markup"]["inline_keyboard"]
        self.assertEqual(edited, [[{"text": "✓ Нет", "callback_data": actions.CHOSEN}]])
        self.assertEqual(self.press(markup, row=0)["text"], "Уже нажато")
        self.assertEqual(len(self.started), 1)

    def test_stranger_and_group_are_ignored(self):
        markup = self.markup("Запускать?\n[[choices: Да | Нет]]")
        self.assertNotIn("text", self.press(markup, user=12345))
        self.assertNotIn("text", self.press(markup, chat={"id": -5, "type": "supergroup"}))
        self.assertEqual(self.started, [])
        self.assertEqual(self.api.of("editMessageReplyMarkup"), [])
        self.assertEqual(self.press(markup)["text"], "Передал мастеру")  # кнопка осталась рабочей для владельца

    def test_expired_after_30_minutes(self):
        markup = self.markup("Запускать?\n[[choices: Да | Нет]]")
        later = time.time() + actions.CHOICE_TTL + 1
        with patch("time.time", return_value=later):
            self.assertIn("устарела", self.press(markup)["text"])
        self.assertEqual(self.started, [])
        self.assertEqual(self.api.of("editMessageReplyMarkup")[-1]["reply_markup"], {"inline_keyboard": []})

    def test_confirm_needs_two_steps(self):
        markup = self.markup("Черновик.\n[[confirm: письмо коллеге: «Завтра в 10»]]")
        self.press(markup)  # ✅ Да
        self.assertEqual(self.started, [])
        second = self.api.of("editMessageReplyMarkup")[-1]["reply_markup"]
        self.assertEqual(second["inline_keyboard"][0][0]["text"], "✅ Точно, да")
        self.press(second)
        self.assertEqual(self.started[0][0], "Да, подтверждаю")
        self.assertIn("письмо коллеге: «Завтра в 10»", self.started[0][1])
        self.assertEqual(self.press(second)["text"], "Уже нажато")
        self.assertEqual(len(self.started), 1)

    def test_confirm_no_cancels(self):
        markup = self.markup("Черновик.\n[[confirm: письмо коллеге]]")
        self.press(markup, col=1)
        self.assertEqual(self.started[0][0], "Нет")
        self.assertIn("не выполняй", self.started[0][1])
        self.assertEqual(self.press(markup)["text"], "Уже нажато")

    def test_forged_step_two_without_step_one(self):
        markup = self.markup("Черновик.\n[[confirm: письмо коллеге]]")
        forged = {"inline_keyboard": actions.confirm_rows(markup["inline_keyboard"][0][0]["callback_data"].split(":")[1], 1)}
        self.press(forged)
        self.assertEqual(self.started, [])

    def test_unknown_token(self):
        self.assertEqual(self.press({"inline_keyboard": actions.choice_rows("deadbeef0000", ["А"])})["text"],
                         "Кнопка больше не действует")


class ButtonPressFlowTests(unittest.TestCase):
    def test_press_goes_to_master_as_message_and_reply_to_buttons(self):
        api = FakeApi()
        seen = {}
        with tempfile.TemporaryDirectory() as tmp, \
             patch.object(bridge, "PENDING_FILE", Path(tmp) / "pending.json"), \
             patch.object(bridge, "ask_master", lambda prompt: seen.setdefault("prompt", prompt) and ("Принял", "run:button-press-test")), \
             patch.object(bridge, "PROGRESS_AFTER", 0), \
             patch("tglib.call", api), \
             patch("threading.Thread") as thread:
            message = {"message_id": 50, "chat": PRIVATE, "text": "Запускать?"}
            bridge.send_button_press(message, "Да", "[нажата кнопка «Да» под твоим сообщением]")
            target, args = thread.call_args.kwargs["target"], thread.call_args.kwargs["args"]
            target(*args)
        self.assertIn("Да\n[нажата кнопка «Да»", seen["prompt"])
        self.assertIn("Запускать?", seen["prompt"])
        sent = api.of("sendMessage")[-1]
        self.assertEqual(sent["text"], "Принял")
        self.assertEqual(sent["reply_parameters"]["message_id"], 50)


class SpeakTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cache = patch.object(bridge, "TTS_CACHE", Path(self.tmp.name) / "cache")
        cache.start()
        self.addCleanup(cache.stop)

    def fake_tts(self, calls):
        def run(cmd, input, **kw):
            calls.append(input)
            Path(cmd[-2]).write_bytes(b"OggS")
            return type("P", (), {"returncode": 0, "stderr": ""})()
        return run

    def test_speech_text_strips_markdown(self):
        text = bridge.speech_text("**Готово.** Смотри [задачу](https://linear.app/x) и `код`.\n> цитата")
        self.assertEqual(text, "Готово. Смотри задачу и код.\nцитата")
        self.assertTrue(bridge.speech_text("Фраза. " * 1000).endswith("Дальше в тексте."))

    def test_synthesize_uses_cache(self):
        calls = []
        with patch("subprocess.run", self.fake_tts(calls)):
            first = bridge.synthesize("Проверка озвучки")
            second = bridge.synthesize("Проверка озвучки")
        self.assertEqual(first, second)
        self.assertEqual(calls, ["Проверка озвучки"])

    def test_press_sends_voice_reply(self):
        api = FakeApi()
        store = actions.Store()
        calls = []
        with patch("tglib.call", api), patch("subprocess.run", self.fake_tts(calls)), \
             patch("threading.Thread") as thread:
            plan = bridge.delivery_plan({"chat": PRIVATE, "message_id": 5}, "**Итог.** " + LONG)
            markup = plan[-1]["data"]["reply_markup"]
            query = {"id": "q", "from": {"id": tglib.OWNER_ID}, "data": markup["inline_keyboard"][0][0]["callback_data"],
                     "message": {"message_id": 60, "chat": PRIVATE, "reply_markup": markup}}
            bridge.handle_callback(query)
            self.assertEqual(api.of("answerCallbackQuery")[-1]["text"], "Озвучиваю…")
            bridge.handle_callback(query)  # двойной тап, пока идёт синтез
            self.assertEqual(api.of("answerCallbackQuery")[-1]["text"], "Уже озвучиваю…")
            self.assertEqual(thread.call_count, 1)
            target, args = thread.call_args.kwargs["target"], thread.call_args.kwargs["args"]
            target(*args)
        self.assertTrue(calls[0].startswith("Итог. Длинный"))
        voice = api.of("sendVoice")[0]
        self.assertEqual(json.loads(voice["reply_parameters"])["message_id"], 60)
        self.assertEqual(api.of("editMessageReplyMarkup"), [])  # 🔊 остаётся, можно повторить

    def test_voice_forbidden_falls_back_to_audio(self):
        api = FakeApi(fail={"sendVoice": "Bad Request: VOICE_MESSAGES_FORBIDDEN"})
        path = Path(self.tmp.name) / "a.ogg"
        path.write_bytes(b"OggS")
        with patch("tglib.call", api):
            tglib.send_voice(1, path, 9)
        self.assertEqual(len(api.of("sendAudio")), 1)

    def test_tts_failure_reports_error(self):
        api = FakeApi()
        failed = type("P", (), {"returncode": 1, "stderr": "boom"})()
        with patch("tglib.call", api), patch("subprocess.run", return_value=failed):
            bridge.speak_worker({"message_id": 60, "chat": PRIVATE}, "tok", "текст")
        self.assertIn("Не получилось озвучить: boom", api.of("sendMessage")[0]["text"])
        self.assertNotIn("tok", bridge.speaking)


class KeyboardTests(unittest.TestCase):
    def setUp(self):
        bot = patch.dict(bridge.BOT, {"id": 1, "username": "bot"})
        bot.start()
        self.addCleanup(bot.stop)

    def msg(self, text, chat=PRIVATE):
        return {"message_id": 3, "from": {"id": tglib.OWNER_ID}, "chat": chat, "text": text}

    def test_start_shows_persistent_keyboard(self):
        api = FakeApi()
        with patch("tglib.call", api):
            bridge.handle(self.msg("/start"))
        markup = api.of("sendMessage")[0]["reply_markup"]
        self.assertTrue(markup["is_persistent"])
        self.assertEqual([b["text"] for b in markup["keyboard"][0]], ["📊 Статус", "📥 Нужно мне"])

    def test_buttons_do_not_reach_master(self):
        for text, report in (("📊 Статус", "status_report"), ("📥 Нужно мне", "needs_report")):
            with patch.object(bridge, report, return_value="отчёт") as local, \
                 patch.object(bridge, "work") as work, patch.object(bridge, "acknowledge") as ack, \
                 patch("tglib.send_text") as send, patch("threading.Thread") as thread:
                bridge.handle(self.msg(text))
                target, args = thread.call_args.kwargs["target"], thread.call_args.kwargs["args"]
                target(*args)
            local.assert_called_once()
            work.assert_not_called()
            ack.assert_not_called()
            send.assert_called_once_with(tglib.OWNER_ID, "отчёт", 3)

    def test_keyboard_text_in_group_is_not_intercepted(self):
        self.enterContext(patch.dict(tglib.CONFIG, allow_groups=True))
        group = {"id": -5, "type": "supergroup", "title": "G"}
        with patch.object(bridge, "status_report") as local, patch.object(bridge, "mentions_bot", return_value=True), \
             patch.object(bridge, "acknowledge"), patch.object(bridge, "persist_input", return_value=True), \
             patch("tglib.remember_chat"), patch("threading.Thread") as thread:
            bridge.handle(self.msg("📊 Статус", group))
        local.assert_not_called()
        self.assertIs(thread.call_args.kwargs["target"], bridge.work)

    def test_needs_report_lists_linear_links(self):
        issues = [{"identifier": "DEMO-1", "title": "Решить [срочно]", "url": "https://linear.app/demo/DEMO-1"}]
        with patch("linear_api.enabled", return_value=True), patch("linear_api.open_issues", return_value=issues) as query:
            text = bridge.needs_report()
            query.assert_called_once_with(needs_owner=True)
            self.assertIn("[DEMO-1](https://linear.app/demo/DEMO-1) Решить (срочно)", text)
            query.return_value = []
            self.assertIn("ничего не ждёт", bridge.needs_report())
            query.side_effect = OSError("network")
            self.assertIn("Linear недоступен", bridge.needs_report())
        with patch("linear_api.enabled", return_value=False), patch("linear_api.open_issues") as query:
            self.assertIn("не подключён", bridge.needs_report())
            query.assert_not_called()

    def test_status_report_from_t3_snapshot(self):
        threads = [
            {"id": bridge.MASTER, "title": "Точи · Telegram", "status": "running", "project": "Мастер", "waiting": False},
            {"id": bridge.ROUTINES, "title": "Рутины", "status": "completed", "project": "Мастер", "waiting": False,
             "startedAt": "2026-11-03T06:00:01Z"},
            {"id": "a", "title": "Пример: сервер", "status": "running", "project": "Пример", "waiting": False,
             "startedAt": "2026-11-03T06:00:00Z"},
            {"id": "b", "title": "Демо: вопрос", "status": "completed", "project": "Мастер", "waiting": True,
             "updatedAt": "2026-11-02T18:00:00Z"},
        ]
        proc = type("P", (), {"stdout": json.dumps(threads), "stderr": ""})()
        with patch("subprocess.run", return_value=proc), patch.object(bridge, "load_pending", return_value={"x": {"stage": "preparing"}}):
            text = bridge.status_report()
        self.assertIn("**Мастер:** работает · из Telegram в работе: 1", text)
        self.assertIn("**Работают (1)**\n- Пример · Пример: сервер", text)
        self.assertIn("**Ждут ответа в T3 (1)**\n- Мастер · Демо: вопрос", text)
        self.assertIn("**Рутины:** последний запуск", text)

    def test_callback_query_in_allowed_updates(self):
        requests = []

        def call(method, data=None, files=None, timeout=30):
            if method == "getMe":
                return {"id": 1, "username": "bot"}
            requests.append(data)
            raise KeyboardInterrupt

        with patch("tglib.call", call), patch.object(bridge, "recover_pending"), \
             patch.object(bridge, "cleanup_inbox"), patch.object(bridge, "cleanup_tts_cache"):
            with self.assertRaises(KeyboardInterrupt):
                bridge.main()
        self.assertIn("callback_query", requests[0]["allowed_updates"])
        self.assertIn("message", requests[0]["allowed_updates"])


if __name__ == "__main__":
    unittest.main()


class QueueStatusTests(unittest.TestCase):
    def test_queue_and_blocked_are_not_free_or_working(self):
        threads = [{'id': bridge.MASTER, 'status': 'completed', 'queued': 3, 'waiting': False},
                   {'id': '219', 'status': 'running', 'waiting': True, 'title': 'DEMO-2', 'project': 'Мастер'}]
        proc = type('P', (), {'stdout': json.dumps(threads), 'stderr': ''})()
        with patch('subprocess.run', return_value=proc), patch.object(bridge, 'load_pending', return_value={}):
            text = bridge.status_report()
        self.assertIn('занят · очередь', text)
        self.assertNotIn('**Работают', text)
        self.assertEqual(text.count('DEMO-2'), 1)


class Bot104Tests(unittest.TestCase):
    """DEMO-3: виджет статуса и эфемерные ответы, с откатом на прежнее поведение."""
    STATUS = "**📊 Статус** · 12:00 UTC\n\n**Мастер:** свободен\n\n**Работают (1)**\n• Код · [DEMO-3](https://linear.app/example/issue/DEMO-3) работа · 5 мин"

    def setUp(self):
        import status_widget
        self.sw = status_widget
        self.state = Path(TEMP.name) / "sw.json"
        self.state.unlink(missing_ok=True)
        self.patches = [patch.object(status_widget, "STATE_FILE", self.state),
                        patch.dict(tglib.CONFIG, {"status_widget_live": True, "ephemeral_replies": True})]
        for p in self.patches:
            p.start()
        self.addCleanup(lambda: [p.stop() for p in self.patches])

    def test_pack_headings_links_and_limits(self):
        chat, public, caption = self.sw.pack(self.STATUS)
        self.assertIn("#Работают (1)", chat)
        self.assertIn("DEMO-3", chat)
        self.assertNotIn("](", chat)
        self.assertEqual(public, "")
        self.assertTrue(caption.startswith("📊 Статус"))
        big = "\n".join(f"• DEMO-{i} " + "слово " * 30 for i in range(80))
        chat, public, _ = self.sw.pack(big)
        self.assertLessEqual(len(chat.encode()), 1024)
        self.assertLessEqual(len(public.encode()), 1024)
        self.assertIn("…ещё", public)

    def test_first_press_sends_then_second_edits(self):
        raw = lambda method, data=None, *a, **k: {"ok": True, "result": {"message_id": 77}}
        with patch.object(tglib, "_raw_request", side_effect=raw) as sent, patch.object(tglib, "call") as call:
            self.assertEqual(self.sw.publish(5, self.STATUS), "sent")
            self.assertEqual(sent.call_args[0][0], "sendWidget")
            self.assertEqual(self.sw.publish(5, self.STATUS), "edited")
            self.assertEqual(call.call_args[0][0], "editMessageWidgetData")
            self.assertEqual(call.call_args[0][1]["message_id"], 77)

    def test_edit_error_sends_new_widget(self):
        self.state.write_text(json.dumps({"chat_id": 5, "message_id": 1}))
        raw = lambda *a, **k: {"ok": True, "result": {"message_id": 99}}
        with patch.object(tglib, "_raw_request", side_effect=raw), \
                patch.object(tglib, "call", side_effect=tglib.TelegramError("edit: 400 message to edit not found")):
            self.assertEqual(self.sw.publish(5, self.STATUS), "sent")
        self.assertEqual(json.loads(self.state.read_text())["message_id"], 99)

    def test_status_press_uses_widget_and_falls_back_to_text(self):
        with patch.object(bridge, "status_report", return_value=self.STATUS), \
                patch.object(self.sw, "publish") as publish, patch.object(tglib, "send_text") as text:
            bridge.reply_local(tglib.OWNER_ID, 1, bridge.status_report)
            publish.assert_called_once()
            text.assert_not_called()
        with patch.object(bridge, "status_report", return_value=self.STATUS), \
                patch.object(self.sw, "publish", side_effect=tglib.TelegramError("boom")), \
                patch.object(tglib, "send_text") as text:
            bridge.reply_local(tglib.OWNER_ID, 1, bridge.status_report)
            text.assert_called_once()

    def test_ephemeral_reply_and_fallback(self):
        ok = {"ok": True, "result": {}}
        with patch.object(tglib, "_raw_request", return_value=ok) as raw, patch.object(tglib, "answer_callback") as answer:
            tglib.answer_ephemeral("cb1", "Передал мастеру")
            data = raw.call_args[0][1]
            self.assertEqual(data["ephemeral_message_parameters"], {"callback_query_id": "cb1"})
            self.assertEqual(data["text"], "Передал мастеру")
            answer.assert_called_once_with("cb1")  # запрос закрыт без текста
        bad = {"ok": False, "error_code": 400, "description": "nope"}
        with patch.object(tglib, "_raw_request", return_value=bad), patch.object(tglib, "answer_callback") as answer:
            tglib.answer_ephemeral("cb2", "Уже нажато")
            answer.assert_called_once_with("cb2", "Уже нажато")  # прежний toast
        with patch.object(tglib, "_raw_request", side_effect=OSError("net")), patch.object(tglib, "answer_callback") as answer:
            tglib.answer_ephemeral("cb3", "Отменено")
            answer.assert_called_once_with("cb3", "Отменено")
        with patch.dict(tglib.CONFIG, {"ephemeral_replies": False}), patch.object(tglib, "_raw_request") as raw, \
                patch.object(tglib, "answer_callback") as answer:
            tglib.answer_ephemeral("cb4", "x")
            raw.assert_not_called()
            answer.assert_called_once_with("cb4", "x")
