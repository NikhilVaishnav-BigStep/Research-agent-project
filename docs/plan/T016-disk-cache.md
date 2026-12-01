# T016: Disk cache for search & page fetches

**Ticket:** T016. Disk cache for search & page fetches: save free-tier quota during development and evaluation.
**Done when (confirmed default):** running the same topic a second time makes no new
search-provider calls or page downloads (served from a disk cache that survives
restarts); entries expire after a configurable TTL; the cache can be switched off
or cleared via config/CLI; tests stay offline.
**Depends on:** T005 (`tools/search.py`), T009 (`tools/fetch.py`).
**Branch:** `feat/T016-disk-cache` off `main`.

## Decisions (confirmed)

* Storage: standard-library `sqlite3` file, no new dependency.
* Cache successes only, on by default, TTL 7 days.

## Design

### `tools/cache.py` (new)

* `DiskCache(path, ttl_seconds)`: JSON values under `(namespace, key)`; keys are any
  JSON value, stored as a sha256. `get` / `set` / `clear(namespace=None)` / `prune()` /
  `stats()`.
* One connection per operation, WAL mode, 5 s busy timeout, so the reader's parallel
  threads and separate processes (API, eval) can share the file. First-use setup
  (mkdir, table, WAL) runs once under a lock: switching to WAL fails at once with
  "database is locked" when raced.
* Expired entries are misses and are deleted when read.
* Never breaks a run: SQLite/OS errors and unreadable values are logged and count as a
  miss (read) or a skipped write.
* `get_cache(settings=None)` → `DiskCache` or `None` when disabled; the default instance
  is `lru_cache`d (`_default_cache`, cleared in `tests/conftest.py`).
* CLI: `python -m tools.cache stats | clear [--namespace search|page] | prune`.

### Callers (cache lives in the tools, so graph, API and eval all share it)

* `tools.search.search(query, k, *, settings=None, cache=USE_SETTINGS)`: key =
  `[chain.name, whitespace-normalised query, k]`, so changing `SEARCH_PROVIDERS` or
  adding a Tavily key gives fresh results. Only non-empty results are stored; an
  unreadable cached entry is refetched.
* `tools.fetch.read_page(url, *, timeout, cache=USE_SETTINGS)`: key = `normalize_url(url)`;
  stores the extracted text. `FetchError`s are never cached. A hit skips the network
  (and the public-host check, which passed when the page was first fetched).

### Settings

`CACHE_ENABLED=true`, `CACHE_DB=data/cache.sqlite`, `CACHE_TTL_HOURS=168` (in
`core/config.py`, `.env.example`, README). `Settings.cache_db_path()` resolves like
`checkpoint_db_path()` (shared `_resolve_db_path`). `.gitignore` also ignores SQLite
`-wal` / `-shm` / `-journal` side files.

## Tests

`tests/test_cache.py`: round trip, namespaces, replace, TTL edge, prune/clear,
persistence across instances, hashed keys, corrupt file and bad JSON as misses,
parallel first use with no lost writes, settings and env wiring, CLI; search (hit,
key includes `k` and chain, empty/failure not cached, expiry, bad cached entry,
bypass); pages (hit across URL forms, failures not cached, configured default); and
a whole-graph re-run that makes no new search or fetch calls. The conftest turns the
cache off for every other test.

## Review on PR #24

1. **Short sections never re-searched:** only a full answer (`k` results) is cached
   (`tools.search.is_cacheable`). A section left short of sources got short, empty or
   failed answers, so none of its queries are cached and the next run really searches
   again (test through the real search node). Remaining edge: a section of 4 full
   answers that all overlap to < 3 unique URLs still replays them for the TTL; a live
   provider would mostly return the same pages anyway.
2. **Fallback answers pinned:** cached only when every result came from the chain's
   first provider, so a ddgs answer after a Tavily failure (or empty answer) is retried.
3. **Retrieval date:** `read_page_entry()` returns `PageText(text, fetched_at)`;
   `fetched_at` is the cache entry's time on a hit. The reader sets
   `Source.retrieved_at` from it (a `read_fn` returning `str` leaves it unchanged).
4. **Expiry race:** the delete of an expired row also matches its `created_at`.
5. **Never raises:** key hashing is inside the `try`; `set()` also catches
   `TypeError`/`ValueError` (unserializable key/value).
6. **Test:** `read_page` ignores a blank or non-string cached value and refetches.

Follow-ups left open (as the review says): file growth (no automatic prune; full page
text stored though the reader keeps 6000 chars) and a minimum-length check so
bot-check / cookie-wall pages are not cached.
