"""The memory box carries notes and chats, and none of the personal life data. All data here is invented."""
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

from defter.box import LOCKED_MESSAGE, export_box, is_locked, make_locked_stub
from defter.__main__ import logged
from defter.recall import recall
from defter.store import read, refresh

SECRET_CHAT = "zebraquokka harbour password is in the blue folder"
SECRET_MAIL = "Subject wombatfjord invoice"


class BoxTest(unittest.TestCase):
    def setUp(self):
        self.temporary = Path(tempfile.mkdtemp())
        vault = self.temporary / "vault"
        (vault / "notes" / "topics").mkdir(parents=True)
        (vault / "notes" / "topics" / "harbour.md").write_text("# Harbour\n\nThe harbour pilot runs weekly audits.\n")
        archive = self.temporary / "archive"
        archive.mkdir()
        (archive / "chat.md").write_text('---\ntype: "conversation"\nharness: "codex"\nsession_id: "c1"\ntitle: "Audit chat"\n'
                                         'started: "2026-11-02T10:00:00+00:00"\n---\n**user** · 10:00Z\n\nplan the harbour audit\n')
        life = self.temporary / "life"
        (life / "whatsapp").mkdir(parents=True)
        (life / "whatsapp" / "WhatsApp Chat with Mira Test.txt").write_text(
            f"02/11/26, 09:16 - Mira Test: {SECRET_CHAT}\n27/11/26, 09:17 - Ben: ok\n")
        mail = life / "gmail" / "me@example.invalid"
        mail.mkdir(parents=True)
        (mail / "messages.jsonl").write_text(
            '{"id": "m1", "time": "2026-11-03T10:00:00+03:00", "from": "Mira <mira@example.invalid>", '
            f'"to": "me@example.invalid", "subject": "{SECRET_MAIL}", "snippet": "pay wombatfjord", "labels": ["INBOX"]}}\n')
        self.db = self.temporary / "cfv.sqlite"
        refresh(self.db, vault, archive=archive, source_name="archive", life=life)
        self.box = self.temporary / "out" / "box.sqlite"

    def tearDown(self):
        shutil.rmtree(self.temporary)

    def test_the_box_holds_notes_and_chats_and_no_life_data_even_in_its_bytes(self):
        with closing(sqlite3.connect(self.db)) as conn:
            self.assertTrue(conn.execute("SELECT count(*) FROM event WHERE kind IN ('whatsapp','email')").fetchone()[0])
        report = export_box(self.db, self.box)
        self.assertEqual(report["events"], {"brain_conversation": 1, "brain_note": 1})
        self.assertEqual(report["removed"], 3)  # two WhatsApp messages, one mail
        raw = self.box.read_bytes().lower()
        for word in (b"zebraquokka", b"wombatfjord", b"mira", b"example.invalid"):
            self.assertNotIn(word, raw, word)
        with closing(sqlite3.connect(self.box)) as conn:
            for table in ("person", "person_alias", "event_person"):
                self.assertEqual(conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0, table)
            self.assertEqual({r[0] for r in conn.execute("SELECT DISTINCT kind FROM brain_change")},
                             {"brain_note", "brain_conversation"})
        self.assertEqual(oct(self.box.stat().st_mode & 0o777), "0o600")

    def test_memory_tools_work_on_the_box(self):
        export_box(self.db, self.box)
        result = recall(self.box, "weekly audits")
        self.assertEqual(result["evidence"][0]["path"], "topics/harbour")
        self.assertTrue(any(e["kind"] == "brain_conversation" for e in recall(self.box, "plan the harbour audit")["evidence"]))
        self.assertIn("weekly audits", read(self.box, "topics/harbour")["text"])

    def test_with_life_the_box_keeps_everything(self):
        report = export_box(self.db, self.box, with_life=True)
        self.assertEqual(report["removed"], 0)
        self.assertEqual(report["events"], {"brain_conversation": 1, "brain_note": 1, "email": 1, "whatsapp": 2})
        self.assertIn(b"zebraquokka", self.box.read_bytes().lower())

    def test_never_overwrites(self):
        export_box(self.db, self.box)
        with self.assertRaises(ValueError):
            export_box(self.db, self.box)

    def test_the_locked_placeholder_makes_memory_tools_say_locked(self):
        stub = self.temporary / "locked.sqlite"
        make_locked_stub(stub)
        self.assertTrue(is_locked(stub))
        self.assertFalse(is_locked(self.db))
        link = self.temporary / "current.sqlite"
        link.symlink_to(stub)
        with self.assertRaises(Exception) as caught:
            logged("recall", {}, lambda: recall(link, "weekly audits"), db=link)
        self.assertEqual(str(caught.exception), LOCKED_MESSAGE)
        self.assertEqual(type(caught.exception).__name__, "ToolError")  # the one type whose text reaches the client
        link.unlink()
        link.symlink_to(self.db)  # unlock swaps the link; the same path now answers
        self.assertEqual(logged("recall", {}, lambda: recall(link, "weekly audits"), db=link)["evidence"][0]["path"],
                         "topics/harbour")


if __name__ == "__main__":
    unittest.main()
