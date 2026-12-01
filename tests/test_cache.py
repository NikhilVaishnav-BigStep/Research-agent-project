"""Disk cache (T016) tests: offline, each on its own temp SQLite file."""

import sqlite3
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache

import pytest

from core import config
from core.config import PROJECT_ROOT, Settings
from tools import cache as cache_module
from tools import fetch, search
from tools.cache import PAGE_NAMESPACE, SEARCH_NAMESPACE, DiskCache, get_cache, main, make_key
from tools.fetch import FetchError, read_page
from tools.search import FallbackSearch, SearchProviderError, SearchResult

HOUR = 3600.0


class Clock:
    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def disk(tmp_path, clock):
    return DiskCache(tmp_path / "sub" / "cache.sqlite", ttl_seconds=HOUR, clock=clock)


# ------------------------------------------------------------------------ DiskCache


def test_round_trip_creates_the_file(disk):
    assert disk.get("page", "u") is None
    disk.set("page", "u", {"text": "héllo", "n": [1, 2]})
    assert disk.get("page", "u") == {"text": "héllo", "n": [1, 2]}
    assert disk.path.exists()


def test_namespaces_and_keys_are_separate(disk):
    disk.set("page", ["a", 1], "x")
    assert disk.get("search", ["a", 1]) is None
    assert disk.get("page", ["a", 2]) is None
    assert disk.get("page", ["a", 1]) == "x"


def test_set_replaces(disk):
    disk.set("page", "u", "old")
    disk.set("page", "u", "new")
    assert disk.get("page", "u") == "new"
    assert disk.stats() == {"page": 1}


def test_entries_expire_after_ttl(disk, clock):
    disk.set("page", "u", "text")
    clock.now += HOUR
    assert disk.get("page", "u") == "text"  # exactly at the TTL: still fresh
    clock.now += 1
    assert disk.get("page", "u") is None
    assert disk.stats() == {}  # an expired entry is deleted when read


def test_prune_and_clear(disk, clock):
    disk.set("page", "old", 1)
    clock.now += 2 * HOUR
    disk.set("page", "new", 2)
    disk.set("search", "q", 3)
    assert disk.prune() == 1
    assert disk.stats() == {"page": 1, "search": 1}
    assert disk.clear("search") == 1
    assert disk.clear() == 1
    assert disk.stats() == {}


def test_persists_across_instances(tmp_path, clock):
    path = tmp_path / "cache.sqlite"
    DiskCache(path, HOUR, clock=clock).set("page", "u", "text")
    assert DiskCache(path, HOUR, clock=clock).get("page", "u") == "text"


def test_keys_are_hashed():
    assert make_key("https://example.com/a") == make_key("https://example.com/a")
    assert len(make_key("x" * 10_000)) == 64


def test_corrupt_file_is_a_miss_not_an_error(tmp_path, caplog):
    path = tmp_path / "cache.sqlite"
    path.write_bytes(b"this is not a sqlite database" * 100)
    broken = DiskCache(path, HOUR)
    assert broken.get("page", "u") is None
    broken.set("page", "u", "text")  # logged, not raised
    assert "Cache" in caplog.text


def test_unreadable_value_is_a_miss(disk):
    disk.set("page", "u", "ok")
    with sqlite3.connect(disk.path) as conn:
        conn.execute("UPDATE cache SET value = 'not json{'")
    assert disk.get("page", "u") is None


def test_parallel_first_use_loses_nothing(disk, caplog):
    """The reader fetches pages on 8 threads: concurrent first writes to a new file
    must all land (setting up WAL mode concurrently used to fail with "locked")."""
    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(lambda i: disk.set("page", f"u{i}", i), range(40)))
        values = list(pool.map(lambda i: disk.get("page", f"u{i}"), range(40)))
    assert values == list(range(40))
    assert disk.stats() == {"page": 40}
    assert "failed" not in caplog.text


def test_ttl_must_be_positive(tmp_path):
    with pytest.raises(ValueError):
        DiskCache(tmp_path / "c.sqlite", 0)


# ------------------------------------------------------------------------- settings


def test_settings_defaults(monkeypatch):
    for name in ("CACHE_ENABLED", "CACHE_DB", "CACHE_TTL_HOURS"):
        monkeypatch.delenv(name, raising=False)
    settings = Settings()
    assert settings.cache_enabled is True
    assert settings.cache_ttl_hours == 168
    assert settings.cache_db_path() == PROJECT_ROOT / "data" / "cache.sqlite"


def test_empty_cache_db_falls_back_to_default():
    assert Settings(cache_db="").cache_db_path() == PROJECT_ROOT / "data" / "cache.sqlite"


def test_get_cache_follows_settings(tmp_path):
    assert get_cache(Settings(cache_enabled=False)) is None
    built = get_cache(Settings(cache_enabled=True, cache_db=tmp_path / "c.sqlite", cache_ttl_hours=2))
    assert built.path == tmp_path / "c.sqlite" and built.ttl_seconds == 2 * HOUR


def test_default_cache_is_off_in_tests():
    assert get_cache() is None


def test_default_cache_reads_env(monkeypatch, tmp_path):
    monkeypatch.setenv("CACHE_ENABLED", "true")
    monkeypatch.setenv("CACHE_DB", str(tmp_path / "env.sqlite"))
    config.get_settings.cache_clear()
    cache_module._default_cache.cache_clear()
    assert get_cache().path == tmp_path / "env.sqlite"


def test_cli_stats_clear_prune(monkeypatch, tmp_path, capsys):
    monkeypatch.setenv("CACHE_DB", str(tmp_path / "cli.sqlite"))
    config.get_settings.cache_clear()
    DiskCache(tmp_path / "cli.sqlite", HOUR).set("page", "u", "t")
    assert main(["stats"]) == 0 and "page=1" in capsys.readouterr().out
    assert main(["prune"]) == 0 and "deleted 0 expired" in capsys.readouterr().out
    assert main(["clear", "--namespace", "page"]) == 0 and "deleted 1" in capsys.readouterr().out
    assert main(["stats"]) == 0 and "empty" in capsys.readouterr().out


# ---------------------------------------------------------------------------- search


class CountingProvider:
    name = "fake"

    def __init__(self, results=None, error=None):
        self.calls = 0
        self.results = results
        self.error = error

    def search(self, query, k=5):
        self.calls += 1
        if self.error:
            raise self.error
        return list(self.results or [])[:k]


HIT = SearchResult(title="EV market", url="https://example.com/ev", snippet="s", provider="fake")


def use_chain(monkeypatch, provider):
    # lru_cache-wrapped like the real one: the conftest calls `_default_search.cache_clear()`.
    monkeypatch.setattr(search, "_default_search", lru_cache(lambda: FallbackSearch([provider])))


def test_repeated_search_is_served_from_cache(monkeypatch, disk):
    provider = CountingProvider([HIT])
    use_chain(monkeypatch, provider)
    first = search.search("EV  market", 5, cache=disk)
    second = search.search("EV market", 5, cache=disk)  # whitespace-normalised: same key
    assert first == second == [HIT]
    assert provider.calls == 1
    assert disk.stats() == {SEARCH_NAMESPACE: 1}


def test_search_key_includes_k_and_provider_chain(monkeypatch, disk):
    provider = CountingProvider([HIT])
    use_chain(monkeypatch, provider)
    search.search("q", 5, cache=disk)
    search.search("q", 3, cache=disk)
    assert provider.calls == 2
    other = CountingProvider([HIT])
    other.name = "other"
    use_chain(monkeypatch, other)
    search.search("q", 5, cache=disk)
    assert other.calls == 1


def test_empty_results_and_failures_are_not_cached(monkeypatch, disk):
    empty = CountingProvider([])
    use_chain(monkeypatch, empty)
    assert search.search("q", cache=disk) == []
    assert search.search("q", cache=disk) == []
    assert empty.calls == 2

    failing = CountingProvider(error=SearchProviderError("429"))
    use_chain(monkeypatch, failing)
    for _ in range(2):
        with pytest.raises(search.SearchError):
            search.search("q", cache=disk)
    assert failing.calls == 2
    assert disk.stats() == {}


def test_expired_search_is_refetched(monkeypatch, disk, clock):
    provider = CountingProvider([HIT])
    use_chain(monkeypatch, provider)
    search.search("q", cache=disk)
    clock.now += HOUR + 1
    search.search("q", cache=disk)
    assert provider.calls == 2


def test_unreadable_cached_search_entry_is_refetched(monkeypatch, disk):
    provider = CountingProvider([HIT])
    use_chain(monkeypatch, provider)
    disk.set(SEARCH_NAMESPACE, ["fake", "q", 5], [{"title": "", "url": "not a url"}])
    assert search.search("q", 5, cache=disk) == [HIT]
    assert provider.calls == 1


def test_search_without_cache_always_calls_provider(monkeypatch):
    provider = CountingProvider([HIT])
    use_chain(monkeypatch, provider)
    search.search("q")  # default cache: disabled in tests
    search.search("q", cache=None)
    assert provider.calls == 2


def test_empty_query_still_rejected_before_cache(disk):
    with pytest.raises(ValueError):
        search.search("  ", cache=disk)


# ------------------------------------------------------------------------------ pages


def counting_fetch(monkeypatch, html="<html><body><p>Article text.</p></body></html>", error=None):
    calls = []

    def fake_fetch(url, timeout=fetch.DEFAULT_TIMEOUT):
        calls.append(url)
        if error:
            raise error
        return html

    monkeypatch.setattr(fetch, "fetch_html", fake_fetch)
    monkeypatch.setattr(fetch, "extract_text", lambda html, url=None: "Article text." if "Article" in html else "")
    return calls


def test_repeated_read_is_served_from_cache(monkeypatch, disk):
    calls = counting_fetch(monkeypatch)
    assert read_page("https://Example.com/a/", cache=disk) == "Article text."
    assert read_page("https://example.com/a#section", cache=disk) == "Article text."  # same normalized URL
    assert calls == ["https://Example.com/a/"]
    assert disk.stats() == {PAGE_NAMESPACE: 1}


def test_unreadable_pages_are_not_cached(monkeypatch, disk):
    calls = counting_fetch(monkeypatch, error=FetchError("HTTPStatusError: 403"))
    for _ in range(2):
        with pytest.raises(FetchError):
            read_page("https://example.com/a", cache=disk)
    calls_empty = counting_fetch(monkeypatch, html="<html></html>")
    for _ in range(2):
        with pytest.raises(FetchError, match="no readable text"):
            read_page("https://example.com/b", cache=disk)
    assert len(calls) == 2 and len(calls_empty) == 2
    assert disk.stats() == {}


def test_read_page_uses_configured_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("CACHE_ENABLED", "true")
    monkeypatch.setenv("CACHE_DB", str(tmp_path / "pages.sqlite"))
    config.get_settings.cache_clear()
    cache_module._default_cache.cache_clear()
    calls = counting_fetch(monkeypatch)
    read_page("https://example.com/a")
    read_page("https://example.com/a")
    assert len(calls) == 1
    assert (tmp_path / "pages.sqlite").exists()


# ------------------------------------------------------------------- whole graph


def test_second_run_of_a_topic_makes_no_network_calls(monkeypatch, tmp_path):
    """Done when: re-running a topic is served from the disk cache (no search quota,
    no page downloads), through the real search and reader nodes."""
    from agents.research import reader as reader_node
    from agents.research import search as search_node
    from agents.research import stubs
    from agents.research.graph import build_research_graph
    from agents.research.state import new_research_state

    monkeypatch.setenv("CACHE_ENABLED", "true")
    monkeypatch.setenv("CACHE_DB", str(tmp_path / "graph.sqlite"))
    config.get_settings.cache_clear()
    cache_module._default_cache.cache_clear()

    class PerQueryProvider(CountingProvider):
        def search(self, query, k=5):
            self.calls += 1
            slug = "-".join(query.lower().split())
            return [
                SearchResult(title=f"{query} {i}", url=f"https://site{i}.example/{slug}", provider=self.name)
                for i in range(k)
            ]

    provider = PerQueryProvider()
    use_chain(monkeypatch, provider)
    fetches = counting_fetch(monkeypatch)
    # Undo the conftest's offline stubs: go through the real tools (and so the cache).
    monkeypatch.setattr(search_node, "_web_search", lambda query, k: search.search(query, k))
    monkeypatch.setattr(reader_node, "_read_page", lambda url: fetch.read_page(url))

    def run():
        graph = build_research_graph(
            {"planner": stubs.planner, "writer": stubs.writer, "verify": stubs.verify}
        )
        return graph.invoke(new_research_state("EVs in India"))

    first = run()
    searches, downloads = provider.calls, len(fetches)
    assert searches > 0 and downloads > 0
    assert all(s.content for s in first["sources"].values())

    second = run()
    assert provider.calls == searches  # no new search-provider calls
    assert len(fetches) == downloads  # no new page downloads
    assert {s.url for s in second["sources"].values()} == {s.url for s in first["sources"].values()}
    assert all(s.content for s in second["sources"].values())
