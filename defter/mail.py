"""Read-only Gmail sync over IMAP into CFV's mail format, for the laptop's life folder.

Each account is a line `<label> <address>` in <life>/gmail/accounts. Its App Password is read from the system keyring
(`secret-tool lookup service brain-mail account <label>`); nothing secret is written to disk. The sync opens Gmail's
All Mail folder read-only (EXAMINE), and fetches with BODY.PEEK, so no message is marked as read. Per message it keeps
headers, Gmail labels and thread id, and a 200-character snippet: never whole bodies or attachments.

Output, per account: <life>/gmail/<address>/messages.jsonl (one message per line, CFV's gmail format) and state.json
(UIDVALIDITY and the last UID read). Each run fetches only messages newer than the last UID; if Gmail resets
UIDVALIDITY, the account is read again from the start.
"""
from __future__ import annotations

import datetime as dt
import imaplib
import json
import os
import re
import subprocess
from email import message_from_bytes, policy
from email.utils import parsedate_to_datetime
from pathlib import Path

HOST, PORT = "imap.gmail.com", 993
BATCH = 200
TEXT_BYTES = 8192  # enough of the body to find the first text part; the snippet keeps 200 characters
SNIPPET = 200
LABELS = {"\\Inbox": "INBOX", "\\Sent": "SENT", "\\Draft": "DRAFT", "\\Important": "IMPORTANT", "\\Starred": "STARRED",
          "\\Spam": "SPAM", "\\Trash": "TRASH"}
_LITERAL = re.compile(rb"\{\d+\}$")


def accounts(life: Path) -> list[tuple[str, str]]:
    path = life / "gmail" / "accounts"
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        parts = line.split()
        if len(parts) == 2 and not line.startswith("#") and "@" in parts[1]:
            out.append((parts[0], parts[1].lower()))
    return out


def keyring_password(label: str) -> str | None:
    try:
        r = subprocess.run(["secret-tool", "lookup", "service", "brain-mail", "account", label],
                           capture_output=True, text=True, timeout=20)
    except FileNotFoundError:
        raise RuntimeError("secret-tool is not installed: sudo apt install libsecret-tools") from None
    return r.stdout.strip().replace(" ", "") or None if r.returncode == 0 else None


def all_mail(conn) -> str:
    """Gmail's All Mail folder, found by its \\All flag so a Turkish-language account works too."""
    typ, rows = conn.list()
    for row in rows or []:
        text = row.decode() if isinstance(row, bytes) else str(row)
        if "\\All" in text:
            m = re.search(r'"([^"]+)"\s*$', text) or re.search(r"\s(\S+)\s*$", text)
            if m:
                return m.group(1)
    return "[Gmail]/All Mail"


def _messages(data) -> list[tuple[bytes, dict[str, bytes]]]:
    """Group an imaplib FETCH response into (attributes text, {section: literal}) per message."""
    out, meta, parts, section = [], b"", {}, None
    for item in data or []:
        if isinstance(item, tuple):
            head, literal = item
            if re.match(rb"^\d+ \(", head):
                if meta:
                    out.append((meta, parts))
                meta, parts = b"", {}
            meta += _LITERAL.sub(b"", head)
            sec = re.search(rb"(BODY\[[^\]]*\](?:<\d+>)?)\s*$", _LITERAL.sub(b"", head).rstrip())
            section = sec.group(1).decode() if sec else f"part{len(parts)}"
            parts[section] = literal
        elif isinstance(item, bytes):
            meta += item
    if meta:
        out.append((meta, parts))
    return out


def _labels(meta: bytes) -> list[str]:
    m = re.search(rb"X-GM-LABELS \(([^)]*)\)", meta)
    if not m:
        return []
    raw = re.findall(rb'"((?:[^"\\]|\\.)*)"|(\S+)', m.group(1))
    names = [(a or b).decode("utf-8", "replace").replace('\\\\', '\\') for a, b in raw]
    return [LABELS.get(n, n) for n in names]


def _snippet(msg) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    try:
        text = part.get_content()
    except (LookupError, ValueError, AssertionError):
        return ""
    if part.get_content_type() == "text/html":
        text = re.sub(r"<[^>]+>", " ", re.sub(r"(?is)<(script|style).*?</\1>", " ", text))
    return " ".join(text.split())[:SNIPPET]


def record(meta: bytes, parts: dict[str, bytes]) -> dict | None:
    header = next((v for k, v in parts.items() if k.startswith("BODY[HEADER")), b"")
    text = next((v for k, v in parts.items() if k.startswith("BODY[TEXT")), b"")
    msg = message_from_bytes(header + b"\r\n" + text, policy=policy.default)
    uid = re.search(rb"UID (\d+)", meta)
    gid = re.search(rb"X-GM-MSGID (\d+)", meta)
    thread = re.search(rb"X-GM-THRID (\d+)", meta)
    when = None
    try:
        when = parsedate_to_datetime(str(msg["Date"]))
    except (TypeError, ValueError, IndexError):
        internal = re.search(rb'INTERNALDATE "([^"]+)"', meta)
        if internal:
            when = dt.datetime.strptime(internal.group(1).decode(), "%d-%b-%Y %H:%M:%S %z")
    if uid is None or when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=dt.timezone.utc)
    try:
        snippet = _snippet(msg)
    except Exception:  # a cut-off or malformed body must not stop the sync
        snippet = ""
    return {"id": (gid.group(1).decode() if gid else f"uid{uid.group(1).decode()}"), "uid": int(uid.group(1)),
            "time": when.isoformat(), "from": str(msg["From"] or "") or None, "to": str(msg["To"] or "") or None,
            "cc": str(msg["Cc"] or "") or None, "subject": str(msg["Subject"] or "") or None, "snippet": snippet,
            "labels": _labels(meta), "thread": thread.group(1).decode() if thread else None}


def sync_account(conn, folder: Path) -> dict:
    """Fetch what is new since the last run into folder/messages.jsonl. `conn` is a logged-in imaplib connection."""
    folder.mkdir(parents=True, exist_ok=True)
    os.chmod(folder, 0o700)
    state_path, out_path = folder / "state.json", folder / "messages.jsonl"
    state = json.loads(state_path.read_text()) if state_path.exists() else {}
    typ, _ = conn.select(f'"{all_mail(conn)}"', readonly=True)
    if typ != "OK":
        raise RuntimeError("could not open All Mail")
    validity = conn.response("UIDVALIDITY")[1][0]
    validity = int(validity) if validity else None
    last = state.get("last_uid", 0) if state.get("uidvalidity") == validity else 0
    mode = "a" if last else "w"
    typ, data = conn.uid("SEARCH", None, f"UID {last + 1}:*")
    uids = [int(x) for x in (data[0] or b"").split() if int(x) > last]
    written = 0
    with open(out_path, mode, encoding="utf-8") as out:
        os.chmod(out_path, 0o600)
        for start in range(0, len(uids), BATCH):
            chunk = uids[start:start + BATCH]
            typ, data = conn.uid("FETCH", ",".join(map(str, chunk)),
                                 f"(UID X-GM-MSGID X-GM-THRID X-GM-LABELS INTERNALDATE BODY.PEEK[HEADER] "
                                 f"BODY.PEEK[TEXT]<0.{TEXT_BYTES}>)")
            for meta, parts in _messages(data):
                rec = record(meta, parts)
                if rec is None:
                    continue
                out.write(json.dumps(rec, ensure_ascii=False) + "\n")
                written += 1
                last = max(last, rec["uid"])
            out.flush()
            state = {"uidvalidity": validity, "last_uid": last,
                     "last_fetch": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")}
            state_path.write_text(json.dumps(state))
    if not uids:
        state.update(uidvalidity=validity, last_uid=last,
                     last_fetch=dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"))
        state_path.write_text(json.dumps(state))
    return {"new": written, "full_read": mode == "w"}


def sync(life: Path, connect=None) -> dict:
    """Sync every configured account. An account without a keyring entry is skipped and reported, not an error."""
    connect = connect or (lambda: imaplib.IMAP4_SSL(HOST, PORT, timeout=60))
    report = {}
    for label, address in accounts(life):
        try:
            password = keyring_password(label)
        except RuntimeError as exc:
            report[label] = f"error: {exc}"
            continue
        if not password:
            report[label] = "no keyring entry: secret-tool store --label 'brain mail' service brain-mail account " + label
            continue
        conn = None
        try:
            conn = connect()
            conn.login(address, password)
            report[label] = sync_account(conn, life / "gmail" / address)
        except (OSError, imaplib.IMAP4.error, RuntimeError) as exc:  # offline, wrong password, Gmail refused: next account
            report[label] = f"error: {type(exc).__name__}: {str(exc)[:200]}"
        finally:
            try:
                if conn is not None:
                    conn.logout()
            except Exception:
                pass
    return report
