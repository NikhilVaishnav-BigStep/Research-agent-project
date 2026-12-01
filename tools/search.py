"""Web search behind one interface, with automatic fallback between providers.

Every caller uses `search(query, k)` and gets back `SearchResult`s (title, url, snippet),
whichever provider actually answered:

    from tools.search import search

    results = search("electric two-wheelers India policy", k=5)
    results[0].title, results[0].url, results[0].snippet, results[0].provider
    sources = [r.to_source() for r in results]      # -> core.models.Source

Providers are tried in the order of `SEARCH_PROVIDERS` (default `tavily,ddgs`). If one
fails (rate limit, quota exhausted, bad key, HTTP/network error, or no answer within
`SEARCH_TIMEOUT` seconds) or returns no results, the next one is tried. `SearchError` is
raised only when every provider fails. Tavily is skipped with a warning when
`TAVILY_API_KEY` is not set, so DuckDuckGo alone works with no keys at all.

Results are cached on disk (`tools.cache`, T016) under the provider chain, the query
and `k`, so a repeated search costs no provider quota until the entry expires
(`CACHE_TTL_HOURS`). `CACHE_ENABLED=false` turns this off. Only a "normal" answer is
cached (see `is_cacheable`): a full list of `k` results from the chain's first
provider. Everything else is retried on the next call:

* empty, short or failed answers, so a section the search node left short of sources
  is really searched again on the next run instead of replaying the same short list;
* fallback answers (the first provider failed or found nothing), so one Tavily rate
  limit does not pin the ddgs results for the whole TTL once Tavily recovers.

Only provider/network failures trigger fallback: adapters translate their library's
errors into `SearchProviderError`, and `OSError` covers connection errors and timeouts.
Any other exception is a bug and propagates.

Rate limits: a provider that answers 429 (`SearchRateLimitError`) is retried up to
`SEARCH_MAX_RETRIES` times with exponential backoff (core/retry.py) before the next
provider is tried. Other failures move on at once.

To add a provider: add its name to `SearchProviderName` (and any settings) in
core/config.py, write a class with `name` and `search(query, k)` that raises
`SearchRateLimitError` for a rate limit and `SearchProviderError` for its library's
other failures, and register a builder in `_BUILDERS`.
"""

import logging
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from functools import lru_cache
from typing import Any, Protocol

from langsmith import traceable
from pydantic import BaseModel, ConfigDict, Field, HttpUrl, ValidationError

from core.config import ConfigError, SearchProviderName, Settings, get_settings
from core.models import Source, normalize_url
from core.retry import call_with_backoff
from tools.cache import SEARCH_NAMESPACE, DiskCache, get_cache

logger = logging.getLogger(__name__)

TAVILY_MAX_RESULTS = 20  # Tavily API upper limit for max_results

# Explicit ddgs engines: every text engine except Grokipedia (AI-generated), which the
# default "auto" queries first. ddgs queries them in this order and stops once it has
# enough results, so fast, rarely-blocked engines go first; DuckDuckGo and Brave often
# time out or return 429 for automated clients, so relying on them alone is fragile.
DDGS_BACKEND = "wikipedia,mojeek,yahoo,startpage,brave,duckduckgo"
# Message ddgs raises when the engines answered but found nothing (it never returns []).
DDGS_NO_RESULTS = "No results found."

# Backoff between retries of a rate-limited provider: waits grow from ~1s, at most 8s.
SEARCH_BACKOFF_BASE = 1.0
SEARCH_BACKOFF_CAP = 8.0

# How the chain waits between retries (looked up when a chain is built; tests replace it).
_sleep = time.sleep


class SearchError(RuntimeError):
    """Raised when every configured search provider failed."""


class SearchProviderError(Exception):
    """A provider's own failure (rate limit, quota, bad key, HTTP error...). Triggers fallback."""


class SearchRateLimitError(SearchProviderError):
    """The provider answered 429. Retried with backoff, then falls back like any provider error."""


# Failures that move the chain on to the next provider. OSError covers ConnectionError,
# TimeoutError (including the per-provider deadline) and requests' RequestException.
FALLBACK_ERRORS = (SearchProviderError, OSError)


class SearchResult(BaseModel):
    """One web search hit, in the same shape regardless of provider."""

    model_config = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

    title: str = Field(min_length=1)
    url: HttpUrl
    snippet: str = ""
    provider: str = Field(default="", description="Which search provider returned this result.")

    def to_source(self, source_id: str = "") -> Source:
        """Convert to the shared `Source` model. Without `source_id` the ID is derived from the URL."""
        return Source(id=source_id, url=self.url, title=self.title, snippet=self.snippet)


class SearchProvider(Protocol):
    """Anything with a `name` and `search(query, k)` can be used as a provider."""

    name: str

    def search(self, query: str, k: int = 5) -> list[SearchResult]: ...


def _check_args(query: str, k: int) -> None:
    if not query or not query.strip():
        raise ValueError("search query must not be empty")
    if k < 1:
        raise ValueError(f"k must be at least 1, got {k}")


def _items(raw: Any) -> list[Mapping[str, Any]]:
    """The dict items of a provider's result list; anything else (None, strings...) is skipped."""
    return [item for item in raw or [] if isinstance(item, Mapping)]


def _to_results(raw: Iterable[Mapping[str, Any]], provider: str, k: int) -> list[SearchResult]:
    """Build up to `k` SearchResults, skipping malformed hits and duplicate URLs."""
    results: list[SearchResult] = []
    seen: set[str] = set()
    for item in raw:
        try:
            result = SearchResult(
                title=item.get("title") or "",
                url=item.get("url") or "",
                snippet=item.get("snippet") or "",
                provider=provider,
            )
        except ValidationError:
            logger.debug("%s: skipping malformed result %r", provider, item)
            continue
        key = normalize_url(str(result.url))
        if key in seen:
            continue
        seen.add(key)
        results.append(result)
        if len(results) == k:
            break
    return results


def _describe(exc: BaseException) -> str:
    """`Type: message` of the underlying error (unwrapping SearchProviderError)."""
    if isinstance(exc, SearchProviderError) and exc.__cause__ is not None:
        exc = exc.__cause__
    return f"{type(exc).__name__}: {exc}"


class TavilySearch:
    """Tavily search API (needs `TAVILY_API_KEY`)."""

    name = "tavily"

    def __init__(self, api_key: str, timeout: float = 10.0) -> None:
        from tavily import TavilyClient  # imported lazily so unused providers cost nothing

        if not api_key:
            # TavilyClient(api_key=None) silently falls back to keyless mode; never allow that.
            raise ConfigError("TAVILY_API_KEY is not set. Add it to your .env file (see .env.example).")
        self._client = TavilyClient(api_key=api_key)
        self._timeout = timeout

    def search(self, query: str, k: int = 5) -> list[SearchResult]:
        from requests import RequestException
        from tavily.errors import (
            BadRequestError,
            ForbiddenError,
            InvalidAPIKeyError,
            MissingAPIKeyError,
            UsageLimitExceededError,
        )
        from tavily.errors import TimeoutError as TavilyTimeoutError

        _check_args(query, k)
        try:
            response = self._client.search(query, max_results=min(k, TAVILY_MAX_RESULTS), timeout=self._timeout)
        except UsageLimitExceededError as exc:  # Tavily raises it for HTTP 429 only
            raise SearchRateLimitError(str(exc)) from exc
        except (
            InvalidAPIKeyError,
            ForbiddenError,  # 403, and 432/433 (plan or pay-as-you-go limit reached)
            BadRequestError,
            MissingAPIKeyError,
            TavilyTimeoutError,
            RequestException,  # other HTTP status errors, connection errors, bad JSON
        ) as exc:
            raise SearchProviderError(str(exc)) from exc
        raw = (
            {"title": r.get("title"), "url": r.get("url"), "snippet": r.get("content")}
            for r in _items(response.get("results"))
        )
        return _to_results(raw, self.name, k)


class DuckDuckGoSearch:
    """DuckDuckGo (and other engines) via the `ddgs` package. No API key needed."""

    name = "ddgs"

    def __init__(self, timeout: float = 10.0, region: str = "us-en", backend: str = DDGS_BACKEND) -> None:
        self._timeout = timeout
        self._region = region
        self._backend = backend

    def search(self, query: str, k: int = 5) -> list[SearchResult]:
        from ddgs import DDGS
        from ddgs.exceptions import DDGSException, RatelimitException

        _check_args(query, k)
        try:
            hits = DDGS(timeout=self._timeout).text(
                query, region=self._region, backend=self._backend, max_results=k
            )
        except RatelimitException as exc:
            raise SearchRateLimitError(str(exc)) from exc
        except DDGSException as exc:
            if str(exc) == DDGS_NO_RESULTS:
                return []
            raise SearchProviderError(str(exc)) from exc  # rate limit, timeout, engine errors
        raw = ({"title": h.get("title"), "url": h.get("href"), "snippet": h.get("body")} for h in _items(hits))
        return _to_results(raw, self.name, k)


class FallbackSearch:
    """Try each provider in order until one returns results.

    With `timeout`, each provider call gets at most that many seconds before it counts as
    failed and the next one is tried. Python threads cannot be killed, so a provider that
    overruns keeps working in the background until its own client timeouts fire; its
    result is discarded.

    With `max_retries`, a provider that raises `SearchRateLimitError` is called again up
    to that many times, waiting with exponential backoff (`backoff_base`, `backoff_cap`)
    in between; each call gets its own `timeout`. `sleep` defaults to `time.sleep`.
    """

    def __init__(
        self,
        providers: Sequence[SearchProvider],
        timeout: float | None = None,
        *,
        max_retries: int = 0,
        backoff_base: float = SEARCH_BACKOFF_BASE,
        backoff_cap: float = SEARCH_BACKOFF_CAP,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        if not providers:
            raise ValueError("FallbackSearch needs at least one provider")
        if max_retries < 0:
            raise ValueError(f"max_retries must be >= 0, got {max_retries}")
        self.providers = list(providers)
        self.timeout = timeout
        self.max_retries = max_retries
        self.backoff_base = backoff_base
        self.backoff_cap = backoff_cap
        self._sleep = sleep or _sleep
        self.name = "+".join(p.name for p in self.providers)

    def _call(self, provider: SearchProvider, query: str, k: int) -> list[SearchResult]:
        if self.timeout is None:
            return provider.search(query, k)
        executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"search-{provider.name}")
        try:
            future = executor.submit(provider.search, query, k)
            done, _ = wait([future], timeout=self.timeout)
            if not done:
                raise TimeoutError(f"no response within {self.timeout:g}s")
            return future.result()
        finally:
            executor.shutdown(wait=False, cancel_futures=True)

    def _call_with_backoff(self, provider: SearchProvider, query: str, k: int) -> list[SearchResult]:
        return call_with_backoff(
            lambda: self._call(provider, query, k),
            should_retry=lambda exc: isinstance(exc, SearchRateLimitError),
            max_retries=self.max_retries,
            base=self.backoff_base,
            cap=self.backoff_cap,
            sleep=self._sleep,
            label=f"Search provider {provider.name!r}",
        )

    def search(self, query: str, k: int = 5) -> list[SearchResult]:
        """Return results from the first provider that succeeds with a non-empty list.

        Returns [] if at least one provider answered but none found anything.
        Raises SearchError if every provider failed.
        """
        _check_args(query, k)
        errors: list[str] = []
        for provider in self.providers:
            try:
                results = self._call_with_backoff(provider, query, k)
            except FALLBACK_ERRORS as exc:
                errors.append(f"{provider.name}: {_describe(exc)}")
                logger.warning(
                    "Search provider %r failed for query %r (%s); trying next provider",
                    provider.name, query, _describe(exc),
                )
                continue
            if results:
                logger.debug("Search provider %r returned %d results for %r", provider.name, len(results), query)
                return results
            logger.info("Search provider %r returned no results for %r; trying next provider", provider.name, query)

        if len(errors) == len(self.providers):
            raise SearchError(f"All search providers failed for query {query!r}: " + "; ".join(errors))
        return []


def _build_tavily(settings: Settings) -> SearchProvider:
    return TavilySearch(api_key=settings.api_key_for("tavily"), timeout=settings.search_timeout)


def _build_ddgs(settings: Settings) -> SearchProvider:
    return DuckDuckGoSearch(timeout=settings.search_timeout)


_BUILDERS: dict[str, Callable[[Settings], SearchProvider]] = {
    "tavily": _build_tavily,
    "ddgs": _build_ddgs,
}


def get_search_provider(settings: Settings | None = None) -> FallbackSearch:
    """Build the provider chain from `SEARCH_PROVIDERS`, skipping providers whose key is missing.

    Raises:
        ConfigError: No configured provider could be built.
    """
    settings = settings or get_settings()
    providers: list[SearchProvider] = []
    skipped: list[str] = []
    for name in dict.fromkeys(settings.search_providers):  # de-duplicate, keep order
        try:
            providers.append(_BUILDERS[name](settings))
        except ConfigError as exc:
            skipped.append(f"{name}: {exc}")
            logger.warning("Skipping search provider %r: %s", name, exc)
    if not providers:
        raise ConfigError("No usable search provider configured. " + "; ".join(skipped))
    return FallbackSearch(
        providers, timeout=settings.search_timeout, max_retries=settings.search_max_retries
    )


@lru_cache
def _default_search() -> FallbackSearch:
    """Provider chain built from `get_settings()`, cached. Call `_default_search.cache_clear()` to rebuild."""
    return get_search_provider()


# Default for `cache=`: use the cache configured by the settings.
USE_SETTINGS: Any = object()


def is_cacheable(results: Sequence[SearchResult], chain: FallbackSearch, k: int) -> bool:
    """True for a full answer (`k` results) from the chain's first provider."""
    return len(results) >= k and all(r.provider == chain.providers[0].name for r in results)


@traceable(run_type="tool", name="search")  # recorded as a tool call in LangSmith (T043 metrics)
def search(
    query: str,
    k: int = 5,
    *,
    settings: Settings | None = None,
    cache: DiskCache | None = USE_SETTINGS,
) -> list[SearchResult]:
    """Search the web for `query` and return up to `k` results, falling back across providers.

    Args:
        cache: Disk cache to use; by default the one from `settings` (None if disabled).
            Pass None to bypass it.

    Raises:
        ValueError: Empty query or k < 1.
        ConfigError: No usable provider is configured.
        SearchError: Every provider failed.
    """
    _check_args(query, k)
    chain = get_search_provider(settings) if settings else _default_search()
    if cache is USE_SETTINGS:
        cache = get_cache(settings)
    key = [chain.name, " ".join(query.split()), k]
    if cache is not None:
        cached = cache.get(SEARCH_NAMESPACE, key)
        if cached is not None:
            try:
                results = [SearchResult.model_validate(item) for item in cached]
            except (ValidationError, TypeError):
                logger.warning("Ignoring an unreadable cached search entry for %r", query)
            else:
                logger.debug("Search cache hit for %r (%d results)", query, len(results))
                return results
    results = chain.search(query, k)
    if cache is not None and is_cacheable(results, chain, k):
        cache.set(SEARCH_NAMESPACE, key, [r.model_dump(mode="json") for r in results])
    return results


__all__ = [
    "DuckDuckGoSearch",
    "FallbackSearch",
    "SearchError",
    "SearchProvider",
    "SearchProviderError",
    "SearchProviderName",
    "SearchRateLimitError",
    "SearchResult",
    "TavilySearch",
    "get_search_provider",
    "search",
]
