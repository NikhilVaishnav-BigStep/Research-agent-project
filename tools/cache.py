"""Disk cache for web searches and page reads (T016): save free-tier quota on re-runs.

    from tools.cache import get_cache

    cache = get_cache()                      # None when CACHE_ENABLED=false
    cache.get("page", url)                   # cached JSON value, or None (miss / expired)
    cache.set("page", url, text)

`tools.search.search()` and `tools.fetch.read_page()` use it automatically, so every
caller (the research graph, the API, the eval harness) shares it. Running the same
topic again makes no new search-provider calls or page downloads until entries are
older than `CACHE_TTL_HOURS` (default 168 h = 7 days).

* **Storage:** one SQLite file (`CACHE_DB`, default `data/cache.sqlite`, git-ignored),
  standard library only. Each operation opens its own connection (WAL mode, busy
  timeout), so the reader's parallel threads and separate processes can share it.
* **What is stored:** JSON values under `(namespace, key)`. A key is any
  JSON-serializable value and is stored hashed, so a long URL or query is fine. Callers store successes only: failures and empty
  results are always retried (see the callers).
* **Never breaks a run:** any SQLite error (locked, corrupt or unwritable file) is
  logged and treated as a miss / skipped write, so the caller just goes to the network.
* **Expiry:** an entry older than the TTL is a miss and is deleted when read. `prune()`
  deletes every expired entry.

Command line:

    uv run python -m tools.cache stats             # entries per namespace
    uv run python -m tools.cache clear [--namespace search|page]
    uv run python -m tools.cache prune             # delete expired entries
"""

import argparse
import hashlib
import json
import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any

from core.config import Settings, get_settings

logger = logging.getLogger(__name__)

SEARCH_NAMESPACE = "search"
PAGE_NAMESPACE = "page"
BUSY_TIMEOUT = 5.0  # seconds to wait for another writer before giving up (counts as a miss)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cache (
    namespace  TEXT NOT NULL,
    key        TEXT NOT NULL,
    value      TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (namespace, key)
)
"""


def make_key(*parts: Any) -> str:
    """Stable key for any JSON-serializable parts (sha256 of their JSON)."""
    raw = json.dumps(parts, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class DiskCache:
    """JSON values in a SQLite file, keyed by namespace + key, expiring after `ttl_seconds`."""

    def __init__(self, path: Path, ttl_seconds: float, *, clock: Callable[[], float] = time.time) -> None:
        if ttl_seconds <= 0:
            raise ValueError("ttl_seconds must be positive")
        self.path = Path(path)
        self.ttl_seconds = ttl_seconds
        self._clock = clock
        self._ready = False
        self._setup_lock = threading.Lock()

    def _setup(self) -> None:
        """Create the file and table and switch to WAL, once per instance.

        Under a lock: switching to WAL needs an exclusive lock and fails at once
        ("database is locked") instead of waiting, so parallel first calls must not race.
        """
        with self._setup_lock:
            if self._ready:
                return
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with closing(sqlite3.connect(self.path, timeout=BUSY_TIMEOUT)) as conn:
                conn.execute("PRAGMA journal_mode=WAL")
                conn.execute(_SCHEMA)
                conn.commit()
            self._ready = True

    def _connect(self) -> sqlite3.Connection:
        if not self._ready:
            self._setup()
        return sqlite3.connect(self.path, timeout=BUSY_TIMEOUT)

    def get(self, namespace: str, key: Any) -> Any | None:
        """The cached value, or None on a miss, an expired entry or a cache error."""
        entry = self.get_entry(namespace, key)
        return None if entry is None else entry[0]

    def get_entry(self, namespace: str, key: Any) -> tuple[Any, datetime] | None:
        """`(value, stored_at)` (UTC), or None on a miss, an expired entry or a cache error.

        Never raises: an unhashable key, a SQLite/OS error or an unreadable value is
        logged and counts as a miss.
        """
        try:
            hashed = make_key(key)
            with closing(self._connect()) as conn:
                row = conn.execute(
                    "SELECT value, created_at FROM cache WHERE namespace = ? AND key = ?",
                    (namespace, hashed),
                ).fetchone()
                if row is None:
                    return None
                value, created_at = row
                if self._clock() - created_at > self.ttl_seconds:
                    # Only the expired row: a fresh value written meanwhile has another created_at.
                    with conn:
                        conn.execute(
                            "DELETE FROM cache WHERE namespace = ? AND key = ? AND created_at = ?",
                            (namespace, hashed, created_at),
                        )
                    return None
            return json.loads(value), datetime.fromtimestamp(created_at, tz=timezone.utc)
        except (sqlite3.Error, OSError, ValueError, TypeError, OverflowError) as exc:
            logger.warning("Cache read failed for %s (%s); treating as a miss", namespace, exc)
            return None

    def set(self, namespace: str, key: Any, value: Any) -> None:
        """Store `value` (JSON-serializable), replacing any entry.

        Never raises: an unserializable key or value, or a SQLite/OS error, is logged
        and the value is simply not cached.
        """
        try:
            payload = json.dumps(value, ensure_ascii=False)
            hashed = make_key(key)
            with closing(self._connect()) as conn, conn:
                conn.execute(
                    "INSERT OR REPLACE INTO cache (namespace, key, value, created_at) VALUES (?, ?, ?, ?)",
                    (namespace, hashed, payload, self._clock()),
                )
        except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
            logger.warning("Cache write failed for %s (%s); continuing without caching", namespace, exc)

    def clear(self, namespace: str | None = None) -> int:
        """Delete every entry (or every entry in `namespace`); returns how many."""
        with closing(self._connect()) as conn, conn:
            if namespace is None:
                return conn.execute("DELETE FROM cache").rowcount
            return conn.execute("DELETE FROM cache WHERE namespace = ?", (namespace,)).rowcount

    def prune(self) -> int:
        """Delete expired entries; returns how many."""
        cutoff = self._clock() - self.ttl_seconds
        with closing(self._connect()) as conn, conn:
            return conn.execute("DELETE FROM cache WHERE created_at < ?", (cutoff,)).rowcount

    def stats(self) -> dict[str, int]:
        """Number of entries per namespace (expired ones included until read or pruned)."""
        with closing(self._connect()) as conn:
            rows = conn.execute("SELECT namespace, COUNT(*) FROM cache GROUP BY namespace ORDER BY namespace")
            return dict(rows.fetchall())


def get_cache(settings: Settings | None = None) -> DiskCache | None:
    """The cache configured by `settings` (default `get_settings()`), or None when disabled.

    Without `settings` the instance is shared (`_default_cache`); clear that with
    `_default_cache.cache_clear()` after changing settings.
    """
    if settings is None:
        return _default_cache()
    return _build(settings)


def _build(settings: Settings) -> DiskCache | None:
    if not settings.cache_enabled:
        return None
    return DiskCache(settings.cache_db_path(), settings.cache_ttl_hours * 3600)


@lru_cache
def _default_cache() -> DiskCache | None:
    return _build(get_settings())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m tools.cache", description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("stats", help="entries per namespace")
    clear = sub.add_parser("clear", help="delete cached entries")
    clear.add_argument("--namespace", choices=[SEARCH_NAMESPACE, PAGE_NAMESPACE])
    sub.add_parser("prune", help="delete expired entries")
    args = parser.parse_args(argv)

    settings = get_settings()
    # The commands work on the file even when caching is switched off for runs.
    cache = DiskCache(settings.cache_db_path(), settings.cache_ttl_hours * 3600)
    if args.command == "stats":
        counts = cache.stats()
        print(f"{cache.path}: " + (", ".join(f"{n}={c}" for n, c in counts.items()) or "empty"))
    elif args.command == "clear":
        print(f"deleted {cache.clear(args.namespace)} entries")
    else:
        print(f"deleted {cache.prune()} expired entries")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
