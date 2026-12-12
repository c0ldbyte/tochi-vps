"""No network calls. A mailbox simulator records every IMAP operation."""
import contextlib
import io
import json
import os
from pathlib import Path
import runpy
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

BIN = Path(__file__).resolve().parents[1] / "bin"
watch = SimpleNamespace(**runpy.run_path(str(BIN / "mail-watch")))
NOW = int(datetime(2026, 1, 1, 12, tzinfo=timezone.utc).timestamp())


def mail(uid, subject="Question", sender="person@example.org", *, flags="", body="Any news?", mid=None,
         extra="", received=NOW):
    date = datetime.fromtimestamp(received, timezone.utc).strftime("%d-%b-%Y %H:%M:%S %z")
    meta = f'1 (UID {uid} FLAGS ({flags}) INTERNALDATE "{date}" BODY[HEADER] {{32}}'.encode()
    raw = (f"From: {sender}\r\nSubject: {subject}\r\nMessage-ID: <{mid or uid}@example.org>\r\n"
           f"{extra}\r\n\r\n").encode()
    return meta, raw, body.encode()


class Inbox:
    def __init__(self):
        self.epoch = 1
        self.calls = []
        self.rows = {1: mail(1)}
        self.sent = set()
        self.sent_folder = False

    def response(self, name):
        value = self.epoch if name == "UIDVALIDITY" else max(self.rows, default=0) + 1
        return name, [str(value).encode()]

    def select(self, folder, readonly):
        assert readonly
        self.sent_folder = folder != "INBOX"
        self.calls.append(("select", folder))
        return "OK", []

    def uid(self, command, *args):
        self.calls.append((command, *args))
        if command == "SEARCH":
            if self.sent_folder:
                return "OK", [b"1" if args[-2:] in self.sent else b""]
            a, b = map(int, args[2].split(":"))
            return "OK", [" ".join(str(i) for i in sorted(self.rows) if a <= i <= b).encode()]
        assert command == "FETCH" and "BODY.PEEK[" in args[1] and not self.sent_folder
        row = self.rows.get(int(args[0]))
        if not row:
            return "OK", [None]
        meta, raw, body = row
        return "OK", [(meta, raw + (body if "PEEK[]" in args[1] else b""))]


class WatchTest(unittest.TestCase):
    def setUp(self):
        home = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, HOME=home))
        self.root = Path(home)
        self.db = self.enterContext(contextlib.closing(sqlite3.connect(":memory:")))
        watch.tables(self.db)
        self.rules = watch.configuration()
        self.alias = "default"
        self.box = "opaque"
        self.imap = Inbox()
        self.now = NOW
        self.emit = self.enterContext(patch.object(watch.subprocess, "run"))
        self.emit.return_value.returncode = 0

    def poll(self):
        watch.scan(self.db, self.imap, self.box, self.alias, set(), self.rules, self.now)
        for kind in ("priority", "ordinary", "bounce"):
            watch.notify(self.db, self.imap, self.box, self.alias, self.rules, self.now, kind)

    def payload(self):
        return self.emit.call_args.kwargs["input"]

    def test_silent_first_connection_and_epoch_change(self):
        self.rules["priority"] = {"@example.org"}
        self.poll()
        self.assertEqual(self.imap.calls, [])
        self.imap.rows[2] = mail(2)
        self.imap.epoch += 1
        self.poll()
        self.poll()
        self.emit.assert_not_called()

    def test_missing_cursor_never_marks_initialized(self):
        with patch.object(self.imap, "response", return_value=("NO", [None])), self.assertRaises(ValueError):
            self.poll()
        self.assertEqual(self.db.execute("select count(*) from boxes").fetchone()[0], 0)
        self.imap.rows[2] = mail(2)
        self.poll()
        self.emit.assert_not_called()

    def test_priority_once_and_no_content_persisted(self):
        self.rules["priority"] = {"@example.org"}
        self.poll()
        self.imap.rows[2] = mail(2, "Confidential question", body="message body")
        self.poll()
        self.imap.rows[3] = mail(3, mid=2)
        self.poll()
        self.emit.assert_called_once()
        self.assertIn("Confidential question", self.payload())
        self.assertNotIn("message body", self.payload())
        self.assertNotIn("example.org", str(self.emit.call_args.args))
        self.assertNotIn("Confidential question", "\n".join(self.db.iterdump()))
        self.assertNotIn("example.org", "\n".join(self.db.iterdump()))

    def test_noise_and_sensitive_subjects_stay_in_inbox(self):
        self.poll()
        self.rules["exclude"] = {"deny@example.org"}
        self.imap.rows.update({
            2: mail(2, "Your verification code 123456"),
            3: mail(3, sender="deny@example.org"),
            4: mail(4, sender="no-reply@example.org"),
            5: mail(5, extra="List-Unsubscribe: <mailto:unsubscribe@example.org>"),
            6: mail(6, body="Thanks!"),
            7: mail(7, body="Do not reply"),
            8: mail(8, body="Thanks!\nOn Monday wrote:\n> A question?"),
            9: mail(9, sender="newsletter@linkedin.com"),
        })
        self.poll()
        self.now += 1800
        self.poll()
        self.emit.assert_not_called()

    def test_linkedin_human_exception(self):
        self.poll()
        self.imap.rows[2] = mail(2, "New InMail", "hit-reply@linkedin.com", extra="Precedence: bulk")
        self.poll()
        self.emit.assert_called_once()

    def test_suppress_already_seen_answered_or_expunged(self):
        self.poll()
        for uid in range(2, 5):
            self.imap.rows[uid] = mail(uid)
        self.poll()
        self.imap.rows[2] = mail(2, flags="\\Seen")
        self.imap.rows[4] = mail(4, flags="\\Answered")
        del self.imap.rows[3]
        self.now += 1800
        self.poll()
        self.emit.assert_not_called()

    def test_sent_thread_is_priority_and_sent_reply_suppresses_digest(self):
        self.rules["sent"] = {"default": "Sent Items"}
        self.imap.sent = {("Message-ID", '"<original@example.org>"'), ("In-Reply-To", '"<3@example.org>"')}
        self.poll()
        self.imap.rows[2] = mail(2, "Re: meeting", extra="In-Reply-To: <original@example.org>")
        self.imap.rows[3] = mail(3)
        self.poll()
        self.assertIn("Re: meeting", self.payload())
        self.now += 1800
        self.poll()
        self.emit.assert_called_once()
        self.assertIn(("select", '"Sent Items"'), self.imap.calls)
        self.assertFalse(self.imap.sent_folder)

    def test_batch_timing(self):
        self.poll()
        self.imap.rows.update({2: mail(2), 3: mail(3)})
        self.now += 1799
        self.poll()
        self.emit.assert_not_called()
        self.now += 1
        self.poll()
        self.assertIn("UID 2", self.payload())
        self.assertIn("UID 3", self.payload())
        self.imap.rows[4] = mail(4, received=self.now)
        self.now += 7199
        self.poll()
        self.emit.assert_called_once()
        self.now += 1
        self.poll()
        self.assertEqual(self.emit.call_count, 2)
        self.assertIn("UID 4", self.payload())

    def test_failed_delivery_retried_with_same_request_id(self):
        self.poll()
        self.imap.rows[2] = mail(2)
        self.now += 1800
        self.emit.return_value.returncode = 1
        with self.assertRaises(RuntimeError):
            self.poll()
        first = self.emit.call_args
        self.emit.return_value.returncode = 0
        self.poll()
        self.assertEqual(self.emit.call_args, first)
        self.poll()
        self.assertEqual(self.emit.call_count, 2)

    def test_search_failure_does_not_drop_mail(self):
        self.poll()
        self.imap.rows[2] = mail(2)
        with patch.object(self.imap, "uid", return_value=("NO", [])), self.assertRaises(watch.mail.MailError):
            self.poll()
        self.now += 4 * 3600
        self.poll()
        self.emit.assert_called_once()

    def test_suppress_messages_older_than_two_days(self):
        self.poll()
        self.imap.rows[2] = mail(2)
        self.now += 48 * 3600
        self.poll()
        self.emit.assert_not_called()

    def test_bounce_daily(self):
        self.now -= 4 * 3600
        self.poll()
        self.imap.rows[2] = mail(2, sender="postmaster@example.org", received=self.now)
        self.poll()
        self.emit.assert_not_called()
        self.now += 3600
        self.poll()
        self.assertIn("Ошибки доставки", self.payload())
        self.imap.rows[3] = mail(3, sender="mailer-daemon@example.org", received=self.now)
        self.poll()
        self.emit.assert_called_once()
        self.now += 86400
        self.poll()
        self.assertEqual(self.emit.call_count, 2)

    def test_multiple_mailboxes_and_no_login_leak(self):
        for alias in ("default", "work"):
            path = watch.mail.account_path(alias)
            path.parent.mkdir(mode=0o700, exist_ok=True, parents=True)
            path.write_text(json.dumps({"host": "imap.example.org", "user": alias, "password": "hidden"}))
            path.chmod(0o600)
        err, out = io.StringIO(), io.StringIO()
        with patch.object(watch.mail, "inbox", side_effect=[RuntimeError("hidden"), contextlib.nullcontext(self.imap)]), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(watch.run(self.db), 1)
        self.assertIn("work", out.getvalue())
        self.assertNotIn("hidden", err.getvalue() + out.getvalue())
        with self.assertRaises(watch.mail.MailError):
            watch.mail.settings("../private")

    def test_status_does_not_contact_network(self):
        path = watch.mail.account_path()
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"host": "imap.example.org", "user": "u", "password": "hidden"}))
        path.chmod(0o600)
        with patch.object(watch.mail, "inbox") as inbox, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(watch.run(self.db, True), 0)
            inbox.assert_not_called()


if __name__ == "__main__":
    unittest.main()
