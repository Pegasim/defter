"""The memory box: a copy of the Defter database that holds only memory (curated notes and agent chats).

It is what the laptop ships, encrypted, to a machine that must never receive personal life data (mail, WhatsApp,
calendar, contacts and the people made from them). Everything else is deleted from a private working copy, the
full-text index is merged so no deleted words linger in it, and `VACUUM INTO` writes a fresh file without the freed
pages, so deleted text cannot be recovered from the box's bytes.
"""
from __future__ import annotations

import datetime as dt
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path

BOX_KINDS = ("brain_note", "brain_conversation", "brain_session")
_PER_EVENT = (("brain_reference", "event_id"), ("passage", "event_id"), ("event_person", "event_id"),
              ("media", "event_id"), ("tag", "event_id"), ("event_track", "event_id"))
_WHOLE = ("person_alias", "person", "person_match", "track", "place", "dream", "dream_eval")


def export_box(db: Path, out: Path, with_life: bool = False) -> dict:
    """Write the memory box of `db` to the new file `out` and report what it holds. With `with_life` the box keeps
    everything (mail, WhatsApp, calendar, contacts, people too): a fresh compacted copy of the whole database."""
    if out.exists():
        raise ValueError(f"{out} exists; remove it first")
    out.parent.mkdir(parents=True, exist_ok=True)
    keep = tuple(sorted({row[0] for row in _kinds(db)} | set(BOX_KINDS))) if with_life else BOX_KINDS
    kinds = ",".join("?" * len(keep))
    dropped = f"SELECT id FROM event WHERE kind NOT IN ({kinds})"
    with tempfile.TemporaryDirectory(dir=out.parent) as work_dir:
        work = Path(work_dir) / "work.sqlite"
        with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as src, \
                closing(sqlite3.connect(work)) as copy:
            src.backup(copy)
        with closing(sqlite3.connect(work)) as conn:
            tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            removed = conn.execute(f"SELECT count(*) FROM event WHERE kind NOT IN ({kinds})", keep).fetchone()[0]
            with conn:
                for table, column in _PER_EVENT:
                    if table in tables:
                        conn.execute(f"DELETE FROM {table} WHERE {column} IN ({dropped})", keep)
                if "event_link" in tables:
                    conn.execute(f"DELETE FROM event_link WHERE a IN ({dropped}) OR b IN ({dropped})", keep * 2)
                conn.execute(f"DELETE FROM event WHERE kind NOT IN ({kinds})", keep)  # triggers clear event_fts
                for table in (() if with_life else _WHOLE):
                    if table in tables:
                        conn.execute(f"DELETE FROM {table}")
                if "brain_change" in tables:
                    conn.execute(f"DELETE FROM brain_change WHERE kind NOT IN ({kinds})", keep)
                conn.execute("DELETE FROM source WHERE id NOT IN (SELECT DISTINCT source_id FROM event)")
                if "embedding" in tables:
                    conn.execute("DELETE FROM embedding WHERE hash NOT IN (SELECT hash FROM passage)")
                conn.execute("INSERT OR REPLACE INTO meta VALUES ('memory_box', ?)",
                             (dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),))
            for fts in ("event_fts", "passage_fts"):  # merge segments so deleted documents' words are gone
                if fts in tables:
                    conn.execute(f"INSERT INTO {fts}({fts}) VALUES ('optimize')")
                    conn.commit()
            conn.execute("VACUUM INTO ?", (str(out),))
    with closing(sqlite3.connect(out.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        counts = dict(conn.execute("SELECT kind, count(*) FROM event GROUP BY kind").fetchall())
        vectors = conn.execute("SELECT count(*) FROM embedding").fetchone()[0] if "embedding" in tables else 0
    out.chmod(0o600)
    return {"events": counts, "removed": removed, "vectors": vectors, "bytes": out.stat().st_size}


def _kinds(db: Path):
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        return conn.execute("SELECT DISTINCT kind FROM event").fetchall()


LOCKED_MESSAGE = ("Memory is locked on this machine: its contents are kept only as an encrypted box until Safa unlocks "
                  "them. This is not 'absent from memory'; say that memory is locked. Ask Safa to unlock it from a "
                  "terminal (laptop: memory-unlock 12; phone: ssh -t to the VPS, /root/memory/bin/unlock 12). Never ask "
                  "for the password in chat.")


def is_locked(path: Path) -> bool:
    """True for the placeholder database that stands in while memory is locked."""
    try:
        with closing(sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            return bool(conn.execute("SELECT 1 FROM meta WHERE key='memory_locked'").fetchone())
    except sqlite3.Error:
        return False


def make_locked_stub(out: Path) -> None:
    """An empty Defter database marked as locked; the memory server reads it while the real box is closed."""
    from .store import refresh  # here, not at the top: store imports this module's neighbours

    if out.exists():
        raise ValueError(f"{out} exists; remove it first")
    with tempfile.TemporaryDirectory() as empty:
        refresh(out, Path(empty) / "vault")
    with closing(sqlite3.connect(out)) as conn:
        conn.execute("INSERT OR REPLACE INTO meta VALUES ('memory_locked', '1')")
        conn.commit()
