"""Offline CLI tests. All homes, transport clients and credentials are synthetic."""

import contextlib
import importlib.machinery
import importlib.util
import io
import json
import os
import sys
import tempfile
import unittest
from email.message import EmailMessage
from pathlib import Path
from unittest.mock import patch


def command(name):
    path = Path(__file__).resolve().parents[1] / "bin" / name
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    loader.exec_module(module)
    return module


telegram = command("tg-send")
mail = command("mail-read")


def invoke(tool, *args, stdin=""):
    out, err = io.StringIO(), io.StringIO()
    with patch.object(sys, "stdin", io.StringIO(stdin)), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        status = tool.main(args)
    return status, out.getvalue(), err.getvalue()


class TemporaryHome(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.home = Path(temp.name)
        self.enterContext(patch.dict(os.environ, HOME=temp.name))

    def save(self, relative, text):
        path = self.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        path.chmod(0o600)
        return path


class TelegramTest(TemporaryHome):
    def setUp(self):
        super().setUp()
        self.token = "12:demo_only"
        self.save("tg-chief/.private/token", self.token)
        self.owner = self.save("tg-chief/.private/owner_id", "34\n")
        self.factory = self.enterContext(patch.object(telegram.http.client, "HTTPSConnection"))
        self.connection = self.factory.return_value
        self.reply = self.connection.getresponse.return_value
        self.reply.status = 200
        self.reply.read.return_value = b'{"ok":true,"result":{"message_id":1}}'

    def test_owner_only_and_literal_stdin(self):
        for args, text in [(("-",), "-hello *text*"), (("hello",), "hello")]:
            self.assertEqual(invoke(telegram, *args, stdin=text), (0, "ok\n", ""))
            self.factory.assert_called_with("api.telegram.org", timeout=15)
            method, path, raw, _ = self.connection.request.call_args.args
            self.assertEqual((method, path), ("POST", f"/bot{self.token}/sendMessage"))
            payload = json.loads(raw)
            self.assertEqual(payload["chat_id"], 34)
            self.assertEqual(payload["text"], text)
            self.assertNotIn("parse_mode", payload)

    def test_fail_closed(self):
        self.assertNotEqual(invoke(telegram, "-", stdin="  ")[0], 0)
        self.owner.chmod(0o644)
        self.assertNotEqual(invoke(telegram, "hi")[0], 0)
        self.owner.chmod(0o600)
        self.owner.write_text("-34")
        self.assertNotEqual(invoke(telegram, "hi")[0], 0)
        self.factory.assert_not_called()

    def test_partial_retry_and_dedup(self):
        args = ("--plain", "--request-id", "reminder:123", "-")
        text = "a" * 4095 + "📌Купить хлеб"
        ok = self.reply.read.return_value
        self.reply.read.side_effect = [ok, OSError(self.token), ok]
        status, out, err = invoke(telegram, *args, stdin=text)
        self.assertEqual(status, 1)
        self.assertNotIn(self.token, out + err)
        self.assertNotIn("Купить", out + err)
        for _ in range(2):
            self.assertEqual(invoke(telegram, *args, stdin=text)[0], 0)
        self.assertEqual(invoke(telegram, *args, stdin="other")[0], 1)
        chunks = [json.loads(call.args[2])["text"] for call in self.connection.request.call_args_list]
        self.assertEqual(chunks, ["a" * 4095, "📌Купить хлеб", "📌Купить хлеб"])

    def test_no_receipt_for_errors(self):
        args = ("--request-id", "test", "hello")
        self.reply.status = 302
        self.assertEqual(invoke(telegram, *args)[0], 1)
        self.reply.status = 200
        self.reply.read.side_effect = [b'{"ok":true,"result":{}}', self.reply.read.return_value]
        self.assertEqual(invoke(telegram, *args)[0], 1)
        self.assertEqual(invoke(telegram, *args)[0], 0)
        self.assertEqual(self.connection.request.call_count, 3)

    def test_multipart_owner_and_caption(self):
        photo = self.home / "picture.png"
        photo.write_bytes(b"\x89PNG\r\n\x1a\n" + b"demo")
        document = self.save('report".txt', "test data")
        for args, path, field, method, caption in [
            (("--photo", str(photo), "Фото"), photo, "photo", "sendPhoto", "Фото"),
            (("--file", str(document), "--caption", "Отчёт"), document, "document", "sendDocument", "Отчёт"),
            (("--file", str(document)), document, "document", "sendDocument", None),
        ]:
            self.assertEqual(invoke(telegram, *args)[0], 0)
            post, url, body, headers = self.connection.request.call_args.args
            self.assertEqual((post, url), ("POST", f"/bot{self.token}/{method}"))
            raw = b"".join(body)
            self.assertEqual(int(headers["Content-Length"]), len(raw))
            self.assertIn(b'name="chat_id"\r\n\r\n34\r\n', raw)
            self.assertIn(f'name="{field}"'.encode(), raw)
            self.assertIn(path.read_bytes(), raw)
            self.assertNotIn(str(self.home).encode(), raw)
            if caption:
                self.assertIn(caption.encode(), raw)
            else:
                self.assertNotIn(b'name="caption"', raw)
            if field == "document":
                self.assertIn(b'filename="report_.txt"', raw)

    def test_attachment_size_image_signature_and_privacy(self):
        file = self.save("document", "hello")
        self.assertEqual(invoke(telegram, "--photo", str(file))[0], 1)
        self.assertEqual(invoke(telegram, "--file", str(file), "📌" * 513)[0], 1)
        self.assertEqual(invoke(telegram, "--file", str(self.owner))[0], 1)
        with file.open("wb") as stream:
            stream.truncate(50 * 1024**2 + 1)
        self.assertEqual(invoke(telegram, "--file", str(file))[0], 1)
        self.factory.assert_not_called()

    def test_attachment_retries_compare_bytes(self):
        file = self.save("document", "hello")
        args = ("--file", str(file), "--request-id", "issue-123")
        self.assertEqual(invoke(telegram, *args)[0], 0)
        self.assertEqual(invoke(telegram, *args)[0], 0)
        file.write_text("changed")
        self.assertEqual(invoke(telegram, *args)[0], 1)
        self.connection.request.assert_called_once()


class MailTest(TemporaryHome):
    def setUp(self):
        super().setUp()
        cfg = dict(host="imap.example.org", port=993, user="reader", password="example only")
        self.cfg = self.save(".config/tochi/mail.json", json.dumps(cfg))
        self.factory = self.enterContext(patch.object(mail.imaplib, "IMAP4_SSL"))
        self.client = self.factory.return_value.__enter__.return_value
        self.client.login.return_value = ("OK", [])
        self.client.select.return_value = ("OK", [b"3"])

    def test_check_no_fetch_and_tls(self):
        status, out, err = invoke(mail, "--check")
        self.assertEqual((status, json.loads(out), err), (0, {"ok": True}, ""))
        self.assertEqual(self.factory.call_args.args, ("imap.example.org", 993))
        tls = self.factory.call_args.kwargs["ssl_context"]
        self.assertTrue(tls.check_hostname)
        self.assertEqual(tls.verify_mode, mail.ssl.CERT_REQUIRED)
        self.client.login.assert_called_once_with("reader", "example only")
        self.client.select.assert_called_once_with("INBOX", readonly=True)
        self.client.uid.assert_not_called()

    def test_unread_headers_only_newest_first(self):
        data = b"Subject: =?utf-8?b?0KLQtdGB0YI=?=\r\nFrom: Reader\r\n\r\n"
        self.client.uid.side_effect = [("OK", [b"3 5 7"]), ("OK", [(b"", data)]), ("OK", [(b"", data)])]
        status, out, err = invoke(mail, "--unread", "--days", "3", "--limit", "2")
        self.assertEqual((status, err), (0, ""))
        rows = json.loads(out)
        self.assertEqual([row["uid"] for row in rows], [7, 5])
        self.assertEqual(rows[0]["subject"], "Тест")
        self.assertNotIn("body", rows[0])
        search, *fetches = self.client.uid.call_args_list
        self.assertEqual(search.args[:3], ("SEARCH", None, "SINCE"))
        self.assertEqual(search.args[-1], "UNSEEN")
        for call in fetches:
            self.assertEqual(call.args[0], "FETCH")
            self.assertIn("BODY.PEEK[HEADER.FIELDS", call.args[-1])

    def test_uid_bounded_plain_preferred_and_attachment_ignored(self):
        message = EmailMessage()
        message.set_content("Текст письма")
        message.add_alternative("<p>HTML</p>", subtype="html")
        message.add_attachment("Не показывать", filename="file.txt")
        self.client.uid.return_value = ("OK", [(b"", message.as_bytes())])
        status, out, err = invoke(mail, "--uid", "5", "--chars", "5")
        self.assertEqual((status, err), (0, ""))
        self.client.uid.assert_called_once_with("FETCH", "5", f"(BODY.PEEK[]<0.{mail.MAX_BODY_BYTES}>)")
        self.assertEqual(json.loads(out)["body"], "Текст")
        self.assertTrue(json.loads(out)["truncated"])

    def test_html_text_and_no_remote_content(self):
        message = EmailMessage()
        message.set_content("<style>p{}</style><p>Hi</p><img src='https://example.org/'><script>bad()</script>", subtype="html")
        self.assertEqual(mail.body_text(message), "Hi")

    def test_empty_or_vanished_and_login_error(self):
        self.client.uid.return_value = ("OK", [b""])
        self.assertEqual(json.loads(invoke(mail)[1]), [])
        self.assertEqual(invoke(mail, "--uid", "123")[0], 1)
        self.client.login.side_effect = mail.imaplib.IMAP4.error("example only")
        status, out, err = invoke(mail, "--check")
        self.assertEqual(status, 1)
        self.assertNotIn("example only", out + err)

    def test_invalid_permissions_or_uid_never_contact_server(self):
        self.cfg.chmod(0o644)
        self.assertEqual(invoke(mail, "--check")[0], 1)
        self.cfg.chmod(0o600)
        for args in [("--uid", "1:*"), ("--uid", "0"), ("--days", "-1"), ("--limit", "101")]:
            with self.assertRaises(SystemExit):
                invoke(mail, *args)
        self.factory.assert_not_called()


if __name__ == "__main__":
    unittest.main()
