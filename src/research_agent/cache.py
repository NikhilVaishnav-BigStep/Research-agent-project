"""Result cache for expensive calls (LLM planning now, web search later).

Nodes look up the *result of their expensive call* (e.g. the planner's LLM
output) by a normalised key before making the call, and store it after a
successful call. A topic or query handled recently is therefore answered from
cache with no LLM call or web search.

We deliberately do **not** use LangGraph's node-level ``CachePolicy``: it
stores the node's whole write set, including routing (``branch:to:...``), and
replays it on a hit. A cached entry would then keep the routing of the graph
that created it, so adding a node after the planner (search) would be
silently skipped for every topic still in cache. Caching only the call result
keeps routing and reducers computed fresh on every run.

Caches implement LangGraph's ``BaseCache`` interface so backends are
interchangeable:

* ``SqliteCache`` (default): survives process restarts.
* ``langgraph.cache.memory.InMemoryCache``: per process, used in tests.

Select with ``RESEARCH_CACHE_BACKEND`` (``sqlite`` | ``memory``) and set the
SQLite file with ``RESEARCH_CACHE_PATH``. A cache failure never fails a run:
reads degrade to a miss and writes are skipped, with a logged warning.
"""

from __future__ import annotations

import logging
import os
import re
import sqlite3
import threading
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from langgraph.cache.base import BaseCache, FullKey, Namespace, ValueT
from langgraph.cache.memory import InMemoryCache
from langgraph.checkpoint.serde.base import SerializerProtocol

logger = logging.getLogger(__name__)

DEFAULT_CACHE_PATH = ".cache/research_cache.sqlite"


def _env_ttl(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


def planner_cache_ttl() -> int:
    """Seconds a cached plan stays valid (``PLANNER_CACHE_TTL``, default 24h)."""
    return _env_ttl("PLANNER_CACHE_TTL", 24 * 60 * 60)


def search_cache_ttl() -> int:
    """Seconds a cached search result stays valid (``SEARCH_CACHE_TTL``, default 6h)."""
    return _env_ttl("SEARCH_CACHE_TTL", 6 * 60 * 60)


def normalize_text(text: str) -> str:
    """Canonical form used in cache keys.

    Case, surrounding/repeated whitespace and trailing punctuation do not
    change the meaning of a topic or query, so they must not cause a miss.
    """
    text = re.sub(r"\s+", " ", text.strip().lower())
    return text.rstrip(" .?!")


def cache_get(cache: BaseCache, namespace: Namespace, key: str) -> Any | None:
    """Return the cached value or ``None``; backend errors count as a miss."""
    try:
        return cache.get([(namespace, key)]).get((namespace, key))
    except Exception:  # a broken cache must never break a run
        logger.warning("cache read failed for %s/%s; treating as miss", namespace, key, exc_info=True)
        return None


def cache_set(cache: BaseCache, namespace: Namespace, key: str, value: Any, ttl: int | None) -> None:
    """Store ``value``; backend errors are logged and ignored."""
    try:
        cache.set({(namespace, key): (value, ttl)})
    except Exception:
        logger.warning("cache write failed for %s/%s; skipping", namespace, key, exc_info=True)


class SqliteCache(BaseCache[ValueT]):
    """A LangGraph-compatible cache stored in a local SQLite file."""

    def __init__(
        self,
        path: str | Path,
        *,
        timeout: float = 5.0,
        serde: SerializerProtocol | None = None,
    ):
        super().__init__(serde=serde)
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.path, timeout=timeout, check_same_thread=False)
        with self._lock, self._conn:
            # WAL lets readers proceed while another process writes.
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS cache (
                    ns TEXT NOT NULL,
                    key TEXT NOT NULL,
                    enc TEXT NOT NULL,
                    val BLOB NOT NULL,
                    expiry REAL,
                    PRIMARY KEY (ns, key)
                )
                """
            )

    @staticmethod
    def _ns(ns: Namespace) -> str:
        return "\x1f".join(ns)

    def get(self, keys: Sequence[FullKey]) -> dict[FullKey, ValueT]:
        now = time.time()
        found: dict[FullKey, ValueT] = {}
        with self._lock:
            for ns, key in keys:
                row = self._conn.execute(
                    "SELECT enc, val FROM cache WHERE ns = ? AND key = ? "
                    "AND (expiry IS NULL OR expiry > ?)",
                    (self._ns(ns), key, now),
                ).fetchone()
                if row is not None:
                    found[(ns, key)] = self.serde.loads_typed((row[0], row[1]))
        return found

    async def aget(self, keys: Sequence[FullKey]) -> dict[FullKey, ValueT]:
        return self.get(keys)

    def set(self, pairs: Mapping[FullKey, tuple[ValueT, int | None]]) -> None:
        now = time.time()
        with self._lock, self._conn:
            # Opportunistic purge so the file does not grow without bound.
            self._conn.execute("DELETE FROM cache WHERE expiry IS NOT NULL AND expiry <= ?", (now,))
            for (ns, key), (value, ttl) in pairs.items():
                enc, val = self.serde.dumps_typed(value)
                expiry = now + ttl if ttl is not None else None
                self._conn.execute(
                    "INSERT OR REPLACE INTO cache (ns, key, enc, val, expiry) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (self._ns(ns), key, enc, val, expiry),
                )

    async def aset(self, pairs: Mapping[FullKey, tuple[ValueT, int | None]]) -> None:
        self.set(pairs)

    def clear(self, namespaces: Sequence[Namespace] | None = None) -> None:
        with self._lock, self._conn:
            if namespaces is None:
                self._conn.execute("DELETE FROM cache")
            else:
                self._conn.executemany(
                    "DELETE FROM cache WHERE ns = ?", [(self._ns(ns),) for ns in namespaces]
                )

    async def aclear(self, namespaces: Sequence[Namespace] | None = None) -> None:
        self.clear(namespaces)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


_default_cache: BaseCache | None = None
_default_cache_lock = threading.Lock()


def get_cache() -> BaseCache:
    """Return the process-wide result cache, created on first use."""
    global _default_cache
    with _default_cache_lock:
        if _default_cache is None:
            backend = os.getenv("RESEARCH_CACHE_BACKEND", "sqlite").strip().lower()
            if backend == "memory":
                _default_cache = InMemoryCache()
            elif backend == "sqlite":
                _default_cache = SqliteCache(os.getenv("RESEARCH_CACHE_PATH", DEFAULT_CACHE_PATH))
            else:
                raise ValueError(f"Unknown RESEARCH_CACHE_BACKEND: {backend!r}")
        return _default_cache
