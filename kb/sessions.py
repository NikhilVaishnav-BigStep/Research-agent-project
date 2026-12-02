"""Chat sessions: which report a session talks to, and its turns, in SQLite (T035).

    from kb.sessions import ChatSessions

    sessions = ChatSessions.from_settings()          # CHAT_DB, default data/chat.sqlite
    sessions.check(session_id, report_id)            # SessionConflictError if it's another report's
    sessions.history(session_id, limit=4)            # last turns, oldest first
    sessions.append(session_id, report_id, turn)     # creates the session on its first turn
    sessions.close()

A session belongs to one report: its first turn binds it, and using the same
session_id with another report is refused, so a follow-up is never rewritten from
another report's conversation. Turns are stored only after an answer was produced
(`kb.chat.chat`), so a failed question leaves no trace. One connection guarded by a
lock (the API runs one worker; `":memory:"` works for tests).
"""

import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from core.config import Settings, get_settings
from kb.answer import Answer

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    report_id  TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS turns (
    session_id TEXT NOT NULL REFERENCES sessions(session_id) ON DELETE CASCADE,
    n          INTEGER NOT NULL,
    question   TEXT NOT NULL,
    standalone TEXT NOT NULL,
    answer     TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (session_id, n)
);
"""


class SessionConflictError(ValueError):
    """The session belongs to another report."""

    def __init__(self, session_id: str, report_id: str) -> None:
        super().__init__(f"session {session_id!r} belongs to another report than {report_id!r}")
        self.session_id = session_id
        self.report_id = report_id


# The retrieved chunks' text is for evaluation only; it would add ~1 KB per chunk to every
# stored turn, so it is not saved (contexts load back with empty text).
_NOT_STORED = {"contexts": {"__all__": {"text"}}}


class ChatTurn(BaseModel):
    """One question and its answer. `standalone_question` is what was actually answered."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    question: str
    standalone_question: str
    answer: Answer
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class ChatSessions:
    """Sessions and their turns in one SQLite file."""

    def __init__(self, path: str | Path) -> None:
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False)
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.executescript(_SCHEMA)
        self._lock = threading.Lock()

    @classmethod
    def from_settings(cls, settings: Settings | None = None) -> "ChatSessions":
        """Sessions in `CHAT_DB`."""
        return cls((settings or get_settings()).chat_db_path())

    def close(self) -> None:
        self._conn.close()

    def report_of(self, session_id: str) -> str | None:
        """The report the session talks to, or None for a new session."""
        with self._lock:
            row = self._conn.execute(
                "SELECT report_id FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
        return row[0] if row else None

    def check(self, session_id: str, report_id: str) -> None:
        """Raise SessionConflictError if the session exists for another report."""
        owner = self.report_of(session_id)
        if owner is not None and owner != report_id:
            raise SessionConflictError(session_id, report_id)

    def history(self, session_id: str, limit: int | None = None) -> list[ChatTurn]:
        """The session's turns, oldest first; with `limit`, only the last `limit` turns."""
        if limit is not None and limit <= 0:
            return []
        query = "SELECT question, standalone, answer, created_at FROM turns WHERE session_id = ? ORDER BY n DESC"
        params: tuple = (session_id,)
        if limit is not None:
            query += " LIMIT ?"
            params = (session_id, limit)
        with self._lock:
            rows = self._conn.execute(query, params).fetchall()
        return [
            ChatTurn(
                question=question,
                standalone_question=standalone,
                answer=Answer.model_validate_json(answer),
                created_at=datetime.fromtimestamp(created, tz=timezone.utc),
            )
            for question, standalone, answer, created in reversed(rows)
        ]

    def append(self, session_id: str, report_id: str, turn: ChatTurn) -> int:
        """Store a turn (creating the session on its first one) and return its number (1, 2, ...).

        Raises:
            SessionConflictError: The session belongs to another report.
        """
        with self._lock, self._conn:
            row = self._conn.execute(
                "SELECT report_id FROM sessions WHERE session_id = ?", (session_id,)
            ).fetchone()
            if row is None:
                self._conn.execute(
                    "INSERT INTO sessions (session_id, report_id, created_at) VALUES (?, ?, ?)",
                    (session_id, report_id, time.time()),
                )
            elif row[0] != report_id:
                raise SessionConflictError(session_id, report_id)
            (n,) = self._conn.execute(
                "SELECT COALESCE(MAX(n), 0) + 1 FROM turns WHERE session_id = ?", (session_id,)
            ).fetchone()
            self._conn.execute(
                "INSERT INTO turns (session_id, n, question, standalone, answer, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    session_id,
                    n,
                    turn.question,
                    turn.standalone_question,
                    turn.answer.model_dump_json(exclude=_NOT_STORED),
                    turn.created_at.timestamp(),
                ),
            )
        return n

    def delete(self, session_id: str) -> bool:
        """Forget a session and its turns. True if it existed."""
        with self._lock, self._conn:
            cursor = self._conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
        return cursor.rowcount > 0


__all__ = ["ChatSessions", "ChatTurn", "SessionConflictError"]
