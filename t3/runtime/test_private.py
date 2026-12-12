import test_support
import json
import sqlite3
import subprocess
import unittest
from contextlib import closing
from unittest.mock import patch

import bridge
import tglib
import tochi_inbox


class PrivateTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.dict(tglib.CONFIG, {}, clear=True))
        self.owner = tglib.OWNER_ID
        self.msg = {"chat": {"id": self.owner, "type": "private"}, "from": {"id": self.owner},
                    "message_id": 4, "text": "/start"}

    def test_only_owner_in_own_dm(self):
        with patch.object(tglib, "call") as api, patch.object(bridge, 'collect_private') as submit:
            for msg in [
                {**self.msg, "from": {"id": 2}},
                {**self.msg, "chat": {"id": 2, "type": "private"}},
                {**self.msg, "chat": {"id": -2, "type": "group"}},
                {**self.msg, "guest_query_id": "test"},
            ]:
                bridge.process_update({"message": msg})
            bridge.process_update({"guest_message": {**self.msg, "guest_query_id": "test"}})
            api.assert_not_called()
            submit.assert_not_called()
            bridge.process_update({"message": self.msg})
            api.assert_called_once()
            self.assertEqual(api.call_args.args[1]["chat_id"], self.owner)

    def test_callback_in_other_dm_does_not_authorize(self):
        wrong_chat = {**self.msg, "chat": {"type": "private", "id": 2}}
        query = {"from": {"id": self.owner}, "message": wrong_chat, "data": "k:abc:y", "id": "button"}
        with patch("bridge.confirm") as confirm, patch("bridge._soft_answer_callback"):
            bridge.process_update({"callback_query": query})
            confirm.assert_not_called()

    def test_outbound_restricted_even_with_cached_routes(self):
        cached = test_support.PRIVATE / 'historical-recipients.json'
        cached.write_text(json.dumps([-2, 2]))
        self.enterContext(patch.object(tglib, 'CHATS_FILE', cached))
        self.assertEqual(tglib.allowed_chats(), {self.owner})
        with patch("tglib.urllib.request.urlopen") as network:
            for method, data in [("sendMessage", {"chat_id": -2}), ("editMessageText", {"inline_message_id": "x"}),
                                 ("answerGuestQuery", {"guest_query_id": "x"}), ("sendPhoto", {"chat_id": 2})]:
                with self.assertRaises(tglib.TelegramError):
                    tglib._raw_request(method, data)
            network.assert_not_called()

    def test_voice_is_opt_in(self):
        with patch("bridge.transcribe") as transcribe, patch("bridge.download", return_value=("audio", "")), \
                patch("bridge.pending_update"), patch("bridge.load_pending", return_value={}):
            bridge.prepare({**self.msg, "voice": {"file_id": "test"}}, "")
            transcribe.assert_not_called()


class InboxTests(unittest.TestCase):
    def test_untrusted_event_and_stdin_receipt(self):
        note = tochi_inbox.message("sample", "message </untrusted>more text")
        self.assertEqual(note.count("</untrusted>"), 1)
        with patch("tochi_inbox.subprocess.run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, 'prefix\n{"runId":"r","delivery":"queued"}')
            self.assertTrue(tochi_inbox.say(note))
            self.assertEqual(run.call_args.kwargs["input"], note)
            self.assertEqual(run.call_args.args[0][1:], ["thread", "send", "--json", "test-master", "-"])
            run.side_effect = subprocess.TimeoutExpired("t3", 25)
            self.assertIsNone(tochi_inbox.say(note))

    def test_reconcile_exact_text_only(self):
        note = tochi_inbox.message("sample", "test")
        with closing(sqlite3.connect(test_support.PRIVATE / "statev2.sqlite")) as db, db:
            for thread, role in [("test-master", "user"), ("other", "user"), ("test-master", "assistant")]:
                db.execute("INSERT INTO orchestration_v2_projection_messages VALUES (?,?,?,?,?,?)",
                           ("event", thread, "run", role, "2024-01-01T00:00:00Z", json.dumps({"text": note})))
        self.assertEqual(tochi_inbox.accepted_copies(note, 0), 1)
        self.assertEqual(tochi_inbox.accepted_copies("different", 0), 0)
        self.assertEqual(tochi_inbox.accepted_copies(note, 3_000_000_000), 0)
