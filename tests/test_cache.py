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
from core.models import normalize_url
from tools.fetch import FetchError, read_page, read_page_entry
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


def test_expiry_does_not_delete_a_value_written_meanwhile(tmp_path):
    """Review: a fresh value written between reading an expired row and deleting it
    must survive (the DELETE also matches the expired row's created_at)."""
    path = tmp_path / "race.sqlite"
    writer = DiskCache(path, HOUR, clock=lambda: 10 * HOUR)
    old = DiskCache(path, HOUR, clock=lambda: 0.0)
    old.set("page", "u", "stale")

    def clock_that_lets_another_process_write():
        writer.set("page", "u", "fresh")  # lands after the SELECT, before the DELETE
        return 10 * HOUR

    reader = DiskCache(path, HOUR, clock=clock_that_lets_another_process_write)
    assert reader.get("page", "u") is None  # it read the stale row
    assert writer.get("page", "u") == "fresh"  # the fresh row survived


def test_unserializable_keys_and_values_never_raise(disk, caplog):
    disk.set("page", object(), "x")
    disk.set("page", "u", {"bad": object()})
    disk.set("page", "nan", float("nan"))  # stored: json allows NaN by default
    assert disk.get("page", object()) is None
    assert disk.get_entry("page", {1, 2}) is None
    assert disk.get("page", "u") is None
    assert caplog.text.count("Cache") >= 3


def test_get_entry_returns_when_it_was_stored(disk, clock):
    disk.set("page", "u", "text")
    stored = clock.now
    clock.now += 60
    value, stored_at = disk.get_entry("page", "u")
    assert value == "text"
    assert stored_at.timestamp() == stored and stored_at.tzinfo is not None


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


def hits(n: int, tag: str = "") -> list[SearchResult]:
    return [SearchResult(title=f"Hit {i}", url=f"https://site{i}.example/{tag}") for i in range(n)]


class CountingProvider:
    """Returns its scripted results (stamped with its own name, as real adapters do)."""

    def __init__(self, results=None, error=None, name="fake"):
        self.name = name
        self.calls = 0
        self.results = results
        self.error = error

    def search(self, query, k=5):
        self.calls += 1
        if self.error:
            raise self.error
        return [r.model_copy(update={"provider": self.name}) for r in (self.results or [])[:k]]


def use_chain(monkeypatch, *providers):
    # lru_cache-wrapped like the real one: the conftest calls `_default_search.cache_clear()`.
    monkeypatch.setattr(search, "_default_search", lru_cache(lambda: FallbackSearch(list(providers))))


def test_repeated_search_is_served_from_cache(monkeypatch, disk):
    provider = CountingProvider(hits(5))
    use_chain(monkeypatch, provider)
    first = search.search("EV  market", 5, cache=disk)
    second = search.search("EV market", 5, cache=disk)  # whitespace-normalised: same key
    assert first == second and len(first) == 5
    assert provider.calls == 1
    assert disk.stats() == {SEARCH_NAMESPACE: 1}


def test_search_key_includes_k_and_provider_chain(monkeypatch, disk):
    provider = CountingProvider(hits(5))
    use_chain(monkeypatch, provider)
    search.search("q", 5, cache=disk)
    search.search("q", 3, cache=disk)
    assert provider.calls == 2
    other = CountingProvider(hits(5), name="other")
    use_chain(monkeypatch, other)
    search.search("q", 5, cache=disk)
    assert other.calls == 1


def test_short_result_list_is_not_cached(monkeypatch, disk):
    """Review #1: a short answer is retried, so a short section can find more next time."""
    provider = CountingProvider(hits(2))
    use_chain(monkeypatch, provider)
    assert len(search.search("niche", 5, cache=disk)) == 2
    provider.results = hits(5)  # the provider has more results now
    assert len(search.search("niche", 5, cache=disk)) == 5
    assert provider.calls == 2
    assert search.search("niche", 5, cache=disk)  # a full answer is cached
    assert provider.calls == 2


def test_fallback_answer_is_not_cached(monkeypatch, disk):
    """Review #2: one Tavily failure must not pin the ddgs answer for the whole TTL."""
    tavily = CountingProvider(hits(5, "t"), error=SearchProviderError("429"), name="tavily")
    ddgs = CountingProvider(hits(5, "d"), name="ddgs")
    use_chain(monkeypatch, tavily, ddgs)

    fallback = search.search("q", 5, cache=disk)
    assert {r.provider for r in fallback} == {"ddgs"}
    assert disk.stats() == {}

    tavily.error = None  # Tavily recovers
    recovered = search.search("q", 5, cache=disk)
    assert {r.provider for r in recovered} == {"tavily"}
    assert tavily.calls == 2
    search.search("q", 5, cache=disk)  # Tavily's own answer is cached
    assert tavily.calls == 2 and ddgs.calls == 1


def test_fallback_after_empty_first_provider_is_not_cached(monkeypatch, disk):
    first = CountingProvider([], name="tavily")
    second = CountingProvider(hits(5), name="ddgs")
    use_chain(monkeypatch, first, second)
    search.search("q", 5, cache=disk)
    search.search("q", 5, cache=disk)
    assert first.calls == 2 and second.calls == 2


def test_is_cacheable():
    chain = FallbackSearch([CountingProvider(name="tavily"), CountingProvider(name="ddgs")])
    full = [r.model_copy(update={"provider": "tavily"}) for r in hits(3)]
    assert search.is_cacheable(full, chain, 3)
    assert not search.is_cacheable(full[:2], chain, 3)
    assert not search.is_cacheable([r.model_copy(update={"provider": "ddgs"}) for r in full], chain, 3)
    assert not search.is_cacheable([], chain, 3)


def test_short_section_is_searched_again_on_the_next_run(monkeypatch, disk):
    """Review #1 end to end: the search node retries a section left short of sources,
    and the retry reaches the provider instead of replaying cached short lists."""
    from agents.research import search as search_node
    from agents.research.state import Outline, OutlineSection, new_research_state

    provider = CountingProvider(hits(1, "only"))  # every query finds the same single page
    use_chain(monkeypatch, provider)
    monkeypatch.setattr(search_node, "_web_search", lambda query, k: search.search(query, k, cache=disk))
    state = new_research_state("EVs")
    state["outline"] = Outline(topic="EVs", sections=[OutlineSection(title="Market")])

    update = search_node.search(state)
    calls = provider.calls
    assert len(update["section_sources"]["market"].source_ids) == 1  # short: 1 of 3

    provider.results = hits(5, "more")  # the web has more now
    state["section_sources"] = update["section_sources"]
    state["sources"] = update["sources"]
    retry = search_node.search(state)
    assert provider.calls > calls
    assert len(retry["section_sources"]["market"].source_ids) >= 3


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
    provider = CountingProvider(hits(5))
    use_chain(monkeypatch, provider)
    search.search("q", cache=disk)
    clock.now += HOUR + 1
    search.search("q", cache=disk)
    assert provider.calls == 2


def test_unreadable_cached_search_entry_is_refetched(monkeypatch, disk):
    provider = CountingProvider(hits(5))
    use_chain(monkeypatch, provider)
    disk.set(SEARCH_NAMESPACE, ["fake", "q", 5], [{"title": "", "url": "not a url"}])
    assert len(search.search("q", 5, cache=disk)) == 5
    assert provider.calls == 1


def test_search_without_cache_always_calls_provider(monkeypatch):
    provider = CountingProvider(hits(5))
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


@pytest.mark.parametrize("bad", ["", "   ", 42, ["text"], {"text": "x"}, None])
def test_blank_or_non_string_cached_page_is_refetched(monkeypatch, disk, bad):
    """Review: a corrupt or foreign page entry is ignored and the page fetched again."""
    calls = counting_fetch(monkeypatch)
    disk.set(PAGE_NAMESPACE, normalize_url("https://example.com/a"), bad)
    assert read_page("https://example.com/a", cache=disk) == "Article text."
    assert len(calls) == 1
    assert disk.get(PAGE_NAMESPACE, normalize_url("https://example.com/a")) == "Article text."


def test_cached_page_keeps_its_download_time(monkeypatch, disk, clock):
    """Review: References must show when the page was downloaded, not the run date."""
    counting_fetch(monkeypatch)
    downloaded = clock.now
    first = read_page_entry("https://example.com/a", cache=disk)
    clock.now = downloaded + 1800  # a later run, 30 min on (inside this cache's 1 h TTL)
    again = read_page_entry("https://example.com/a", cache=disk)
    assert again.text == first.text
    assert again.fetched_at.timestamp() == downloaded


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
