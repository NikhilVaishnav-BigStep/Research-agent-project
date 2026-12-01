"""SQLite checkpointer so research runs can pause (outline approval) and resume by thread_id.

    from agents.research.checkpoint import get_checkpointer

    checkpointer = get_checkpointer()            # file from CHECKPOINT_DB
    graph = build_research_graph(checkpointer=checkpointer)
    ...
    checkpointer.conn.close()                    # when the app shuts down

State survives process restarts: a run paused in one process can be resumed from
another that opens the same file.
"""

import sqlite3
from pathlib import Path

from langgraph.checkpoint.sqlite import SqliteSaver

from agents.research.state import checkpoint_serde
from core.config import Settings, get_settings


def get_checkpointer(
    path: str | Path | None = None, *, settings: Settings | None = None
) -> SqliteSaver:
    """Open (creating if needed) the checkpoint database and return a SqliteSaver.

    Uses `checkpoint_serde()` so the state's pydantic models load back as models.

    Args:
        path: Database file, or ":memory:". Defaults to `CHECKPOINT_DB` from config.
        settings: Settings to use instead of `get_settings()` (handy in tests).
    """
    if path is None:
        path = (settings or get_settings()).checkpoint_db_path()
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    # check_same_thread=False is safe: SqliteSaver serialises access with its own lock.
    conn = sqlite3.connect(str(path), check_same_thread=False)
    return SqliteSaver(conn, serde=checkpoint_serde())
