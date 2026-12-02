"""IMAP mail sync against a fake Gmail server; nothing touches a real mailbox. All data is invented."""
import json
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from email.message import EmailMessage
from pathlib import Path
from unittest import mock

from defter import mail
from defter.store import refresh


def message(subject, frm, to, body, html=None, date="Tue, 03 Nov 2026 10:00:00 +0300"):
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"], msg["Date"] = subject, frm, to, date
    msg["Message-ID"] = f"<{abs(hash(subject))}@example.invalid>"
    msg.set_content(body)
    if html:
        msg.add_alternative(html, subtype="html")
    return msg.as_bytes()


class FakeGmail:
    """Answers like imaplib: tuples of (attributes {n}, literal) per section, then b')'."""

    def __init__(self, validity=7):
        self.validity, self.messages, self.selected, self.specs, self.logins = validity, {}, None, [], []

    def add(self, uid, raw, labels, thread=900):
        self.messages[uid] = (raw, labels, thread)

    def login(self, user, password):
        self.logins.append((user, password))
        return "OK", [b"ok"]

    def list(self):
        return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\All \\HasNoChildren) "/" "[Gmail]/T&APw-m Postalar"']

    def select(self, mailbox, readonly=False):
        self.selected = (mailbox, readonly)
        return "OK", [str(len(self.messages)).encode()]

    def response(self, code):
        return code, [str(self.validity).encode()]

    def uid(self, command, *args):
        if command == "SEARCH":
            low = int(args[1].split()[1].split(":")[0])
            hits = [u for u in sorted(self.messages) if u >= low] or ([max(self.messages)] if self.messages else [])
            return "OK", [" ".join(map(str, hits)).encode()]
        self.specs.append(args[1])
        out = []
        for n, uid in enumerate(int(x) for x in args[0].split(",")):
            raw, labels, thread = self.messages[uid]
            header, _, text = raw.partition(b"\n\n")
            text = text[:mail.TEXT_BYTES]
            out.append((b'%d (UID %d X-GM-MSGID %d X-GM-THRID %d X-GM-LABELS (%s) INTERNALDATE "03-Nov-2026 10:00:00 +0300" '
                        b'BODY[HEADER] {%d}' % (n + 1, uid, 1000 + uid, thread, labels, len(header) + 2), header + b"\n\n"))
            out.append((b" BODY[TEXT]<0> {%d}" % len(text), text))
            out.append(b")")
        return "OK", out

    def logout(self):
        return "BYE", [b"bye"]


class MailSyncTest(unittest.TestCase):
    def setUp(self):
        self.temporary = Path(tempfile.mkdtemp())
        self.life = self.temporary / "life"
        (self.life / "gmail").mkdir(parents=True)
        (self.life / "gmail" / "accounts").write_text("# label address\npersonal me@example.invalid\n")
        self.server = FakeGmail()
        self.server.add(1, message("Harbour plan", "Mira Test <mira@example.invalid>", "me@example.invalid", "x" * 600),
                        b"\\Inbox \\Important")
        self.server.add(2, message("Re: Harbour plan", "Me <me@example.invalid>", "Mira Test <mira@example.invalid>",
                                   "On it.", html="<p>On it.</p>"), b'"\\\\Sent" "Bilun/Leads"')
        self.server.add(4, message("Win money", "Spam <s@example.invalid>", "me@example.invalid", "buy"), b"\\Spam")
        self.folder = self.life / "gmail" / "me@example.invalid"

    def tearDown(self):
        shutil.rmtree(self.temporary)

    def run_sync(self):
        with mock.patch.object(mail, "keyring_password", return_value="abcdefghijklmnop"):
            return mail.sync(self.life, connect=lambda: self.server)

    def lines(self):
        return [json.loads(x) for x in (self.folder / "messages.jsonl").read_text().splitlines()]

    def test_first_sync_reads_all_mail_read_only_and_keeps_headers_labels_and_a_snippet(self):
        self.assertEqual(self.run_sync(), {"personal": {"new": 3, "full_read": True}})
        self.assertEqual(self.server.logins, [("me@example.invalid", "abcdefghijklmnop")])
        self.assertEqual(self.server.selected, ('"[Gmail]/T&APw-m Postalar"', True))  # found by \All, opened read-only
        self.assertTrue(all("BODY.PEEK[" in spec and "BODY[" not in spec.replace("BODY.PEEK[", "") for spec in self.server.specs))
        first, reply, spam = self.lines()
        self.assertEqual((first["subject"], first["labels"], first["thread"]), ("Harbour plan", ["INBOX", "IMPORTANT"], "900"))
        self.assertEqual(len(first["snippet"]), 200)
        self.assertEqual((reply["labels"], reply["snippet"]), (["SENT", "Bilun/Leads"], "On it."))
        self.assertEqual(spam["labels"], ["SPAM"])
        self.assertEqual(first["time"], "2026-11-03T10:00:00+03:00")
        state = json.loads((self.folder / "state.json").read_text())
        self.assertEqual((state["uidvalidity"], state["last_uid"]), (7, 4))
        self.assertEqual(oct(self.folder.stat().st_mode & 0o777), "0o700")
        self.assertEqual(oct((self.folder / "messages.jsonl").stat().st_mode & 0o777), "0o600")

    def test_later_runs_fetch_only_new_mail_and_a_gmail_reset_reads_again(self):
        self.run_sync()
        self.assertEqual(self.run_sync(), {"personal": {"new": 0, "full_read": False}})  # IMAP returns the last UID for N:*
        self.server.add(9, message("New", "Ana <ana@example.invalid>", "me@example.invalid", "hello"), b"\\Inbox")
        self.assertEqual(self.run_sync(), {"personal": {"new": 1, "full_read": False}})
        self.assertEqual([m["subject"] for m in self.lines()], ["Harbour plan", "Re: Harbour plan", "Win money", "New"])
        self.server.validity = 8
        self.assertEqual(self.run_sync(), {"personal": {"new": 4, "full_read": True}})
        self.assertEqual(len(self.lines()), 4)  # rewritten, not appended

    def test_an_account_without_a_keyring_entry_is_skipped(self):
        with mock.patch.object(mail, "keyring_password", return_value=None):
            report = mail.sync(self.life, connect=lambda: self.server)
        self.assertIn("secret-tool store", report["personal"])
        self.assertEqual(self.server.logins, [])

    def test_a_refused_login_is_reported_and_the_next_account_still_syncs(self):
        (self.life / "gmail" / "accounts").write_text("bad bad@example.invalid\npersonal me@example.invalid\n")
        server = self.server

        class Refusing(FakeGmail):
            def login(self, user, password):
                raise mail.imaplib.IMAP4.error("[AUTHENTICATIONFAILED] Invalid credentials")

        servers = iter([Refusing(), server])
        with mock.patch.object(mail, "keyring_password", return_value="x"):
            report = mail.sync(self.life, connect=lambda: next(servers))
        self.assertTrue(report["bad"].startswith("error: error: [AUTHENTICATIONFAILED]"))
        self.assertEqual(report["personal"]["new"], 3)
        with mock.patch.object(mail, "keyring_password", side_effect=RuntimeError("secret-tool is not installed")):
            self.assertEqual(mail.sync(self.life, connect=lambda: server)["personal"], "error: secret-tool is not installed")

    def test_synced_mail_reaches_the_timeline_without_you_or_spam(self):
        self.run_sync()
        refresh(self.temporary / "cfv.sqlite", self.temporary / "vault", life=self.life)
        with closing(sqlite3.connect(self.temporary / "cfv.sqlite")) as conn:
            rows = conn.execute("SELECT title, json_extract(payload,'$.direction') FROM event WHERE kind='email' ORDER BY title").fetchall()
            self.assertEqual(rows, [("Harbour plan", "in"), ("Re: Harbour plan", "out")])
            people = {r[0] for r in conn.execute("SELECT alias FROM person_alias WHERE source_kind='email'")}
            self.assertEqual(people, {"mira@example.invalid"})


if __name__ == "__main__":
    unittest.main()
