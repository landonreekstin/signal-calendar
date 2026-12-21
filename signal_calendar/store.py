"""SQLite state: a short rolling buffer of chat text, and the proposals made from it.

Chat text is kept for `keep_seconds` (48 h by default) and then deleted; the store is not
meant to be backed up.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from dataclasses import dataclass

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  peer TEXT NOT NULL, ts INTEGER NOT NULL, from_me INTEGER NOT NULL, text TEXT NOT NULL,
  received INTEGER NOT NULL, PRIMARY KEY (peer, ts, from_me)
);
CREATE TABLE IF NOT EXISTS peers (
  peer TEXT PRIMARY KEY, name TEXT, last_activity INTEGER NOT NULL,
  dirty INTEGER NOT NULL DEFAULT 0, next_try INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS proposals (
  id INTEGER PRIMARY KEY, peer TEXT NOT NULL, title TEXT NOT NULL,
  start_epoch INTEGER NOT NULL, ics TEXT NOT NULL, uid TEXT NOT NULL,
  note_ts INTEGER, status TEXT NOT NULL, created INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS proposals_note ON proposals (note_ts);
"""


@dataclass
class PendingProposal:
    id: int
    title: str
    ics: str
    uid: str
    start_epoch: int


class Store:
    def __init__(self, path: str):
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)

    def _x(self, sql: str, args: tuple = ()) -> list:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    # -- messages ---------------------------------------------------------------

    def add_message(self, peer: str, name: str | None, ts: int, from_me: bool, text: str, now: int) -> None:
        self._x(
            "INSERT OR IGNORE INTO messages VALUES (?,?,?,?,?)",
            (peer, ts, int(from_me), text, now),
        )
        self._x(
            """INSERT INTO peers (peer, name, last_activity, dirty) VALUES (?,?,?,1)
               ON CONFLICT(peer) DO UPDATE SET last_activity=excluded.last_activity, dirty=1,
               name=COALESCE(excluded.name, peers.name)""",
            (peer, name, now),
        )

    def due_peers(self, now: int, debounce: int) -> list[tuple[str, str | None]]:
        return self._x(
            "SELECT peer, name FROM peers WHERE dirty=1 AND last_activity<=? AND next_try<=?",
            (now - debounce, now),
        )

    def transcript(self, peer: str) -> list[tuple[int, bool, str]]:
        rows = self._x("SELECT ts, from_me, text FROM messages WHERE peer=? ORDER BY ts", (peer,))
        return [(ts, bool(me), text) for ts, me, text in rows]

    def mark_done(self, peer: str) -> None:
        self._x("UPDATE peers SET dirty=0, next_try=0 WHERE peer=?", (peer,))

    def retry_later(self, peer: str, at: int) -> None:
        self._x("UPDATE peers SET next_try=? WHERE peer=?", (at, peer))

    # -- proposals --------------------------------------------------------------

    def is_duplicate(self, peer: str, start_epoch: int, window: int = 2 * 3600) -> bool:
        return bool(
            self._x(
                "SELECT 1 FROM proposals WHERE peer=? AND ABS(start_epoch-?)<? LIMIT 1",
                (peer, start_epoch, window),
            )
        )

    def add_proposal(self, peer: str, title: str, start_epoch: int, ics: str, uid: str, now: int) -> int:
        with self._lock:
            cur = self._db.execute(
                "INSERT INTO proposals (peer,title,start_epoch,ics,uid,status,created) VALUES (?,?,?,?,?,'new',?)",
                (peer, title, start_epoch, ics, uid, now),
            )
            return int(cur.lastrowid)

    def set_sent(self, pid: int, note_ts: int) -> None:
        self._x("UPDATE proposals SET note_ts=?, status='pending' WHERE id=?", (note_ts, pid))

    def set_status(self, pid: int, status: str) -> None:
        self._x("UPDATE proposals SET status=? WHERE id=?", (status, pid))

    def pending_by_note(self, note_ts: int) -> PendingProposal | None:
        rows = self._x(
            "SELECT id,title,ics,uid,start_epoch FROM proposals WHERE note_ts=? AND status='pending'",
            (note_ts,),
        )
        return PendingProposal(*rows[0]) if rows else None

    # -- housekeeping -------------------------------------------------------------

    def expire(self, now: int, keep_seconds: int, proposal_ttl: int) -> None:
        cutoff = now - keep_seconds
        self._x("DELETE FROM messages WHERE received<?", (cutoff,))
        self._x("DELETE FROM peers WHERE last_activity<? AND dirty=0", (cutoff,))
        self._x(
            "UPDATE proposals SET status='expired' WHERE status IN ('new','pending') AND (created<? OR start_epoch<?)",
            (now - proposal_ttl, now),
        )
        # Keep decided proposals a month for dedupe, then drop them.
        self._x("DELETE FROM proposals WHERE created<?", (now - 30 * 86400,))


def now_s() -> int:
    return int(time.time())
