"""Search tests. Tavily and ddgs clients are replaced with fakes; no network calls are made."""

import logging
import time

import ddgs
import pytest
import requests
import tavily
from ddgs.exceptions import DDGSException, RatelimitException
from pydantic import ValidationError

from core.config import ConfigError, Settings
from core.models import make_source_id
from tools import search as search_mod
from tools.search import (
    DuckDuckGoSearch,
    FallbackSearch,
    SearchError,
    SearchProviderError,
    SearchRateLimitError,
    SearchResult,
    TavilySearch,
    get_search_provider,
    search,
)

TAVILY_RESPONSE = {
    "query": "q",
    "results": [
        {"title": "EV policy", "url": "https://gov.example/ev", "content": "FAME III subsidy...", "score": 0.9},
        {"title": "EV policy (dup)", "url": "https://gov.example/ev/", "content": "same page", "score": 0.8},
        {"title": "", "url": "https://no-title.example", "content": "dropped"},
        {"title": "Bad URL", "url": "not-a-url", "content": "dropped"},
        None,  # malformed item must not discard the whole response
        {"title": "EV market", "url": "https://news.example/market", "content": "Sales grew..."},
        {"title": "Third", "url": "https://third.example", "content": "..."},
    ],
}

DDGS_HITS = [
    {"title": "DDG one", "href": "https://ddg.example/1", "body": "first"},
    {"title": "DDG two", "href": "https://ddg.example/2", "body": "second"},
]


class FakeTavilyClient:
    """Stands in for tavily.TavilyClient. Set `error` to simulate a failure."""

    error: Exception | None = None
    calls: list[dict] = []

    def __init__(self, api_key=None, **kwargs):
        self.api_key = api_key

    def search(self, query, **kwargs):
        FakeTavilyClient.calls.append({"query": query, "api_key": self.api_key, **kwargs})
        if FakeTavilyClient.error:
            raise FakeTavilyClient.error
        return TAVILY_RESPONSE


class FakeDDGS:
    """Stands in for ddgs.DDGS."""

    error: Exception | None = None
    calls: list[dict] = []
    hits: list = DDGS_HITS

    def __init__(self, timeout=None, **kwargs):
        self.timeout = timeout

    def text(self, query, **kwargs):
        FakeDDGS.calls.append({"query": query, "timeout": self.timeout, **kwargs})
        if FakeDDGS.error:
            raise FakeDDGS.error
        return FakeDDGS.hits


@pytest.fixture(autouse=True)
def fake_clients(monkeypatch):
    FakeTavilyClient.error, FakeTavilyClient.calls = None, []
    FakeDDGS.error, FakeDDGS.calls, FakeDDGS.hits = None, [], DDGS_HITS
    monkeypatch.setattr(tavily, "TavilyClient", FakeTavilyClient)
    monkeypatch.setattr(ddgs, "DDGS", FakeDDGS)


@pytest.fixture(autouse=True)
def backoff_sleeps(monkeypatch):
    """Rate-limit backoff never really waits here; the waits are recorded instead."""
    sleeps: list[float] = []
    monkeypatch.setattr(search_mod, "_sleep", sleeps.append)
    return sleeps


@pytest.fixture
def settings():
    return Settings(tavily_api_key="tvly-test-key", search_timeout=7)


class StubProvider:
    def __init__(self, name, results=None, error=None, delay=0.0):
        self.name, self.results, self.error, self.delay, self.calls = name, results or [], error, delay, 0

    def search(self, query, k=5):
        self.calls += 1
        time.sleep(self.delay)
        if self.error:
            raise self.error
        return self.results[:k]


def result(n, provider="stub"):
    return SearchResult(title=f"R{n}", url=f"https://site{n}.example/page", snippet="s", provider=provider)


# --- SearchResult -------------------------------------------------------------


def test_search_result_to_source():
    r = SearchResult(title="  T  ", url="https://a.example/x", snippet="snip", provider="tavily")
    src = r.to_source()
    assert (src.title, str(src.url), src.snippet) == ("T", "https://a.example/x", "snip")
    assert src.id == make_source_id("https://a.example/x")


@pytest.mark.parametrize("bad", [{"title": "", "url": "https://a.example"}, {"title": "T", "url": "ftp:/x"}])
def test_search_result_validation(bad):
    with pytest.raises(ValidationError):
        SearchResult(**bad)


# --- Tavily adapter -----------------------------------------------------------


def test_tavily_maps_results_dedupes_and_skips_malformed():
    results = TavilySearch(api_key="tvly-key", timeout=3).search("ev policy", k=5)
    assert [r.title for r in results] == ["EV policy", "EV market", "Third"]
    assert results[0].snippet == "FAME III subsidy..."
    assert {r.provider for r in results} == {"tavily"}
    call = FakeTavilyClient.calls[0]
    assert call == {"query": "ev policy", "api_key": "tvly-key", "max_results": 5, "timeout": 3}


def test_tavily_limits_to_k_and_caps_max_results():
    assert len(TavilySearch(api_key="k").search("q", k=2)) == 2
    TavilySearch(api_key="k").search("q", k=50)
    assert FakeTavilyClient.calls[-1]["max_results"] == search_mod.TAVILY_MAX_RESULTS


def test_tavily_errors_become_provider_errors():
    FakeTavilyClient.error = tavily.InvalidAPIKeyError("bad key")
    with pytest.raises(SearchProviderError) as info:
        TavilySearch(api_key="k").search("q")
    assert not isinstance(info.value, SearchRateLimitError)
    assert isinstance(info.value.__cause__, tavily.InvalidAPIKeyError)


def test_tavily_429_becomes_rate_limit_error():
    FakeTavilyClient.error = tavily.UsageLimitExceededError("limit")  # Tavily's HTTP 429
    with pytest.raises(SearchRateLimitError) as info:
        TavilySearch(api_key="k").search("q")
    assert isinstance(info.value.__cause__, tavily.UsageLimitExceededError)


def test_tavily_handles_missing_results_key(monkeypatch):
    monkeypatch.setattr(FakeTavilyClient, "search", lambda self, query, **kw: {"results": None})
    assert TavilySearch(api_key="k").search("q") == []


def test_tavily_without_key_refuses_keyless_mode():
    with pytest.raises(ConfigError, match="TAVILY_API_KEY"):
        TavilySearch(api_key="")


# --- ddgs adapter -------------------------------------------------------------


def test_ddgs_maps_results():
    results = DuckDuckGoSearch(timeout=4).search("ev policy", k=5)
    assert [(r.title, str(r.url), r.snippet) for r in results] == [
        ("DDG one", "https://ddg.example/1", "first"),
        ("DDG two", "https://ddg.example/2", "second"),
    ]
    assert {r.provider for r in results} == {"ddgs"}
    assert FakeDDGS.calls[0] == {
        "query": "ev policy",
        "timeout": 4,
        "region": "us-en",
        "backend": search_mod.DDGS_BACKEND,
        "max_results": 5,
    }


def test_ddgs_backend_excludes_grokipedia():
    assert "grokipedia" not in search_mod.DDGS_BACKEND
    assert "auto" not in search_mod.DDGS_BACKEND


def test_ddgs_no_results_exception_means_empty_list():
    FakeDDGS.error = DDGSException("No results found.")
    assert DuckDuckGoSearch().search("zzqx nothing matches") == []


def test_ddgs_rate_limit_becomes_rate_limit_error():
    FakeDDGS.error = RatelimitException("202 Ratelimit")
    with pytest.raises(SearchRateLimitError, match="Ratelimit") as info:
        DuckDuckGoSearch().search("q")
    assert isinstance(info.value.__cause__, RatelimitException)


def test_ddgs_other_errors_become_provider_errors():
    FakeDDGS.error = DDGSException("https://html.duckduckgo.com 403 Forbidden")
    with pytest.raises(SearchProviderError, match="403") as info:
        DuckDuckGoSearch().search("q")
    assert not isinstance(info.value, SearchRateLimitError)
    assert isinstance(info.value.__cause__, DDGSException)


def test_ddgs_skips_non_dict_hits():
    FakeDDGS.hits = [None, "junk", *DDGS_HITS]
    assert [r.title for r in DuckDuckGoSearch().search("q")] == ["DDG one", "DDG two"]


def test_ddgs_only_with_no_results_returns_empty_list_not_error():
    """No Tavily key + zero hits: search() must return [] rather than raise SearchError."""
    FakeDDGS.error = DDGSException("No results found.")
    assert search("zzqx nothing matches", settings=Settings()) == []


# --- Fallback chain -----------------------------------------------------------


def test_primary_success_does_not_call_fallback():
    primary, backup = StubProvider("a", [result(1)]), StubProvider("b", [result(2)])
    assert FallbackSearch([primary, backup]).search("q") == [result(1)]
    assert backup.calls == 0


def test_falls_back_on_exception_and_logs_warning(caplog):
    primary = StubProvider("a", error=TimeoutError("read timed out"))
    backup = StubProvider("b", [result(2)])
    with caplog.at_level(logging.WARNING, logger="tools.search"):
        assert FallbackSearch([primary, backup]).search("q") == [result(2)]
    assert "'a' failed" in caplog.text and "TimeoutError" in caplog.text


def test_falls_back_on_empty_results():
    backup = StubProvider("b", [result(2)])
    assert FallbackSearch([StubProvider("a", []), backup]).search("q") == [result(2)]


def test_all_providers_fail_raises_search_error():
    wrapped = SearchProviderError("quota")
    wrapped.__cause__ = tavily.UsageLimitExceededError("quota")
    chain = FallbackSearch([StubProvider("a", error=wrapped), StubProvider("b", error=ConnectionError("y"))])
    with pytest.raises(SearchError, match=r"a: UsageLimitExceededError: quota; b: ConnectionError: y"):
        chain.search("q")


def test_one_failure_and_one_empty_returns_empty_list():
    chain = FallbackSearch([StubProvider("a", error=SearchProviderError("x")), StubProvider("b", [])])
    assert chain.search("q") == []


@pytest.mark.parametrize("bug", [KeyError("results"), TypeError("bad arg"), AttributeError("x")])
def test_code_bugs_are_not_swallowed(bug):
    backup = StubProvider("b", [result(2)])
    with pytest.raises(type(bug)):
        FallbackSearch([StubProvider("a", error=bug), backup]).search("q")
    assert backup.calls == 0


@pytest.mark.parametrize("timeout", [None, 5])
def test_works_with_and_without_deadline(timeout):
    assert FallbackSearch([StubProvider("a", [result(1)])], timeout=timeout).search("q") == [result(1)]


def test_slow_provider_hits_deadline_and_falls_back(caplog):
    slow, backup = StubProvider("slow", [result(1)], delay=1.0), StubProvider("b", [result(2)])
    start = time.monotonic()
    with caplog.at_level(logging.WARNING, logger="tools.search"):
        assert FallbackSearch([slow, backup], timeout=0.1).search("q") == [result(2)]
    assert time.monotonic() - start < 0.5
    assert "no response within 0.1s" in caplog.text


def test_deadline_on_every_provider_raises_search_error():
    chain = FallbackSearch([StubProvider("a", delay=0.5), StubProvider("b", delay=0.5)], timeout=0.05)
    with pytest.raises(SearchError, match="a: TimeoutError: no response within 0.05s"):
        chain.search("q")


def test_provider_own_timeout_error_is_reported_as_is():
    chain = FallbackSearch([StubProvider("a", error=TimeoutError("read timed out"))], timeout=5)
    with pytest.raises(SearchError, match="a: TimeoutError: read timed out"):
        chain.search("q")


@pytest.mark.parametrize("query, k", [("", 5), ("   ", 5), ("q", 0)])
def test_invalid_arguments(query, k):
    with pytest.raises(ValueError):
        FallbackSearch([StubProvider("a")]).search(query, k)


def test_fallback_needs_a_provider():
    with pytest.raises(ValueError):
        FallbackSearch([])


# --- Rate-limit backoff (T022) ---------------------------------------------------


class FlakyProvider(StubProvider):
    """Raises `errors` in turn (one per call), then returns its results."""

    def __init__(self, name, errors, results):
        super().__init__(name, results=results)
        self.errors = list(errors)

    def search(self, query, k=5):
        self.calls += 1
        if self.errors:
            raise self.errors.pop(0)
        return self.results[:k]


def test_rate_limited_provider_is_retried_with_growing_waits():
    sleeps = []
    limited = FlakyProvider("a", [SearchRateLimitError("429")] * 3, [result(1)])
    other = StubProvider("b", results=[result(2)])
    chain = FallbackSearch([limited, other], max_retries=3, backoff_base=1, backoff_cap=8, sleep=sleeps.append)
    assert chain.search("q") == [result(1)]  # the same provider answered in the end
    assert (limited.calls, other.calls) == (4, 0)
    # Exponential: retry n waits within [d/2, d], d = 1, 2, 4.
    assert [d / 2 <= s <= d for s, d in zip(sleeps, [1, 2, 4])] == [True, True, True]


def test_backoff_wait_is_capped():
    sleeps = []
    limited = FlakyProvider("a", [SearchRateLimitError("429")] * 5, [result(1)])
    FallbackSearch([limited], max_retries=5, backoff_base=1, backoff_cap=3, sleep=sleeps.append).search("q")
    assert len(sleeps) == 5 and max(sleeps) <= 3


def test_exhausted_retries_fall_back_to_next_provider(caplog):
    sleeps = []
    limited = StubProvider("a", error=SearchRateLimitError("429"))
    other = StubProvider("b", results=[result(2)])
    chain = FallbackSearch([limited, other], max_retries=2, sleep=sleeps.append)
    with caplog.at_level(logging.WARNING):
        assert chain.search("q") == [result(2)]
    assert (limited.calls, other.calls, len(sleeps)) == (3, 1, 2)
    assert "retry 1/2" in caplog.text and "retry 2/2" in caplog.text


def test_retry_after_over_the_cap_falls_back_at_once(caplog):
    # Tavily and ddgs don't send Retry-After today; a provider that does and asks for
    # longer than the cap is not retried (an 8 s wait would only earn another 429).
    from types import SimpleNamespace

    cause = RuntimeError("HTTP 429")
    cause.response = SimpleNamespace(headers={"retry-after": "30"})  # what the provider's SDK error carries
    error = SearchRateLimitError("429")
    error.__cause__ = cause
    limited = StubProvider("a", error=error)
    other = StubProvider("b", results=[result(2)])
    chain = FallbackSearch([limited, other], max_retries=2, backoff_cap=8, sleep=pytest.fail)
    with caplog.at_level(logging.WARNING):
        assert chain.search("q") == [result(2)]
    assert (limited.calls, other.calls) == (1, 1)
    assert "Retry-After 30s is over the 8s cap" in caplog.text


def test_all_providers_rate_limited_raise_search_error():
    chain = FallbackSearch(
        [StubProvider("a", error=SearchRateLimitError("429")), StubProvider("b", error=SearchRateLimitError("429"))],
        max_retries=1,
        sleep=lambda s: None,
    )
    with pytest.raises(SearchError, match="a: SearchRateLimitError: 429; b: SearchRateLimitError: 429"):
        chain.search("q")


@pytest.mark.parametrize("error", [SearchProviderError("bad key"), ConnectionError("down")])
def test_other_failures_are_not_retried(error):
    sleeps = []
    failing = StubProvider("a", error=error)
    chain = FallbackSearch([failing, StubProvider("b", results=[result(2)])], max_retries=3, sleep=sleeps.append)
    assert chain.search("q") == [result(2)]
    assert (failing.calls, sleeps) == (1, [])


def test_each_retry_gets_its_own_deadline():
    # Two slow calls, each just under the per-call timeout, then success: no TimeoutError.
    class SlowThenLimited(StubProvider):
        def search(self, query, k=5):
            self.calls += 1
            time.sleep(0.15)
            if self.calls < 3:
                raise SearchRateLimitError("429")
            return [result(1)]

    provider = SlowThenLimited("a")
    chain = FallbackSearch([provider], timeout=0.5, max_retries=2, sleep=lambda s: None)
    assert chain.search("q") == [result(1)] and provider.calls == 3


def test_negative_max_retries_rejected():
    with pytest.raises(ValueError, match="max_retries"):
        FallbackSearch([StubProvider("a")], max_retries=-1)


def test_chain_uses_search_max_retries_setting(settings):
    assert get_search_provider(settings).max_retries == 2  # default
    assert get_search_provider(settings.model_copy(update={"search_max_retries": 0})).max_retries == 0


def test_default_chain_backs_off_on_tavily_429(settings, backoff_sleeps):
    FakeTavilyClient.error = tavily.UsageLimitExceededError("Rate limit exceeded")
    results = search("q", k=2, settings=settings)
    assert [r.provider for r in results] == ["ddgs", "ddgs"]  # retries used up, then fallback
    assert len(FakeTavilyClient.calls) == 3 and len(backoff_sleeps) == 2
    assert 0.5 <= backoff_sleeps[0] <= 1 <= backoff_sleeps[1] <= 2  # ~1s, then ~2s


# --- Done-when: simulated Tavily failure falls back to ddgs ---------------------


@pytest.mark.parametrize(
    "error",
    [
        tavily.UsageLimitExceededError("Usage limit exceeded"),  # rate limit / quota
        tavily.InvalidAPIKeyError("Invalid API key"),
        tavily.errors.TimeoutError(7),
        requests.HTTPError("503 Server Error"),
        ConnectionError("network down"),
    ],
    ids=["rate-limit", "bad-key", "tavily-timeout", "http-5xx", "network"],
)
def test_simulated_tavily_failure_falls_back_to_ddgs(settings, error):
    FakeTavilyClient.error = error
    results = search("electric two-wheelers India", k=5, settings=settings)
    # Tavily was tried first; a rate limit is retried SEARCH_MAX_RETRIES (2) times first.
    rate_limited = isinstance(error, tavily.UsageLimitExceededError)
    assert len(FakeTavilyClient.calls) == (3 if rate_limited else 1)
    assert [r.provider for r in results] == ["ddgs", "ddgs"]
    assert [r.title for r in results] == ["DDG one", "DDG two"]


def test_tavily_used_when_healthy(settings):
    results = search("q", k=2, settings=settings)
    assert [r.provider for r in results] == ["tavily", "tavily"]
    assert FakeDDGS.calls == []


# --- Factory & config ---------------------------------------------------------


def test_chain_order_follows_config(settings):
    assert get_search_provider(settings).name == "tavily+ddgs"
    flipped = settings.model_copy(update={"search_providers": ["ddgs", "tavily"]})
    assert get_search_provider(flipped).name == "ddgs+tavily"


def test_missing_tavily_key_skips_tavily(caplog):
    with caplog.at_level(logging.WARNING, logger="tools.search"):
        chain = get_search_provider(Settings())
    assert chain.name == "ddgs"
    assert "TAVILY_API_KEY" in caplog.text


def test_no_usable_provider_raises_config_error():
    with pytest.raises(ConfigError, match="No usable search provider"):
        get_search_provider(Settings(search_providers=["tavily"]))


def test_settings_parse_comma_separated_providers(monkeypatch):
    monkeypatch.setenv("SEARCH_PROVIDERS", " DDGS , tavily ")
    monkeypatch.setenv("SEARCH_TIMEOUT", "4.5")
    s = Settings()
    assert s.search_providers == ["ddgs", "tavily"]
    assert s.search_timeout == 4.5


@pytest.mark.parametrize("value", ["bing", ""])
def test_settings_reject_bad_providers(monkeypatch, value):
    monkeypatch.setenv("SEARCH_PROVIDERS", value)
    with pytest.raises(ValidationError):
        Settings()


def test_default_search_uses_env_config(monkeypatch):
    monkeypatch.setenv("TAVILY_API_KEY", "env-key")
    FakeTavilyClient.error = tavily.UsageLimitExceededError("limit")
    assert [r.provider for r in search("q")] == ["ddgs", "ddgs"]
    assert FakeTavilyClient.calls[0]["api_key"] == "env-key"
