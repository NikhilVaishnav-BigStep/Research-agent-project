"""Search node: per-section web queries -> sources with stable IDs (S1, S2, ...).

For every outline section that has not been searched yet, the node runs
QUERIES_PER_SECTION web searches (`build_queries`), turns the hits into `Source`s
and records the queries and source IDs under `section_sources[section_id]`, so
later nodes can read and write each section from its own sources.

Source IDs:

* `S1`, `S2`, ... in first-seen order (outline order, then query order, then rank).
* URLs are de-duplicated with `normalize_url`, within and across sections; a page
  found for two sections keeps one ID and is listed under both.
* Stable across runs: a URL already in `state["sources"]` keeps its ID and new
  URLs continue from the highest existing `S<n>`, so re-searching one section
  never renumbers sources that other sections cite.

Re-searching: sections that already have a `section_sources` entry are skipped.
To search one section again, delete its entry (`{"section_sources": {id: None}}`).

A query whose providers all fail (`SearchError`) is logged to `errors` and the
run continues. If every query of a section fails, the section gets no
`section_sources` entry, so running the node again retries it. Missing search configuration (`ConfigError`) and bugs propagate.
"""

import logging
import re
from collections.abc import Callable
from typing import Any

from agents.research.state import ErrorRecord, OutlineSection, ResearchState, SectionSources
from core.models import Source, normalize_url
from tools import search as search_tool
from tools.search import SearchError, SearchResult

logger = logging.getLogger(__name__)

NODE_NAME = "search"
QUERIES_PER_SECTION = 2
RESULTS_PER_QUERY = 5
MAX_QUERY_CHARS = 300  # Tavily rejects very long queries
SOURCE_ID_PREFIX = "S"
_SOURCE_ID_RE = re.compile(rf"{SOURCE_ID_PREFIX}(\d+)")

SearchFn = Callable[[str, int], list[SearchResult]]


def _clean(text: str) -> str:
    return " ".join(text.split())


def _truncate(query: str, limit: int = MAX_QUERY_CHARS) -> str:
    """Cut at a word boundary so the query stays under `limit` characters."""
    if len(query) <= limit:
        return query
    cut = query[:limit]
    return cut.rsplit(" ", 1)[0] if " " in cut else cut


def _with_topic(topic: str, text: str) -> str:
    """Prefix `text` with the topic unless it already mentions it."""
    return text if topic.casefold() in text.casefold() else f"{topic} {text}"


def build_queries(topic: str, section: OutlineSection, n: int = QUERIES_PER_SECTION) -> list[str]:
    """Up to `n` distinct web queries for one section: the section title first,
    then its subtopics, each anchored to the topic."""
    topic = _clean(topic)
    candidates = [section.title, *section.subtopics]
    queries: list[str] = []
    seen: set[str] = set()
    for candidate in candidates:
        text = _clean(candidate)
        if not text:
            continue
        query = _truncate(_with_topic(topic, text))
        key = query.casefold()
        if key in seen:
            continue
        seen.add(key)
        queries.append(query)
        if len(queries) == n:
            break
    return queries


class SourceRegistry:
    """Hands out `S<n>` IDs, reusing the ID of any URL seen before."""

    def __init__(self, existing: dict[str, Source]) -> None:
        self._by_url = {normalize_url(str(s.url)): sid for sid, s in existing.items()}
        numbers = [int(m.group(1)) for sid in existing if (m := _SOURCE_ID_RE.fullmatch(sid))]
        self._next = max(numbers, default=0) + 1
        self.new: dict[str, Source] = {}

    def add(self, result: SearchResult) -> str:
        """Return the ID for `result`'s URL, registering a new source if unseen."""
        key = normalize_url(str(result.url))
        if key in self._by_url:
            return self._by_url[key]
        source_id = f"{SOURCE_ID_PREFIX}{self._next}"
        self._next += 1
        self._by_url[key] = source_id
        self.new[source_id] = result.to_source(source_id=source_id)
        return source_id


def _web_search(query: str, k: int) -> list[SearchResult]:
    """Default search: the configured provider chain. Looked up at call time so
    tests can replace it."""
    return search_tool.search(query, k)


def make_search_node(
    search_fn: SearchFn | None = None,
    *,
    queries_per_section: int = QUERIES_PER_SECTION,
    results_per_query: int = RESULTS_PER_QUERY,
):
    """Search node using `search_fn(query, k)` (default: `tools.search.search`)."""
    if queries_per_section < 1 or results_per_query < 1:
        raise ValueError("queries_per_section and results_per_query must be at least 1")

    def search(state: ResearchState) -> dict[str, Any]:
        outline = state.get("outline")
        if outline is None:
            return {}
        run = search_fn or _web_search
        done = state.get("section_sources") or {}
        registry = SourceRegistry(state.get("sources") or {})
        section_sources: dict[str, SectionSources] = {}
        errors: list[ErrorRecord] = []

        for section in outline.sections:
            if section.id in done:
                continue
            queries = build_queries(outline.topic, section, queries_per_section)
            source_ids: list[str] = []
            answered = False  # did any query get an answer (even an empty one)?
            for query in queries:
                try:
                    results = run(query, results_per_query)
                except SearchError as exc:
                    logger.warning("Search failed for section %r, query %r: %s", section.id, query, exc)
                    errors.append(ErrorRecord(node=NODE_NAME, message=f"[{section.id}] {exc}"))
                    continue
                answered = True
                for result in results:
                    source_id = registry.add(result)
                    if source_id not in source_ids:
                        source_ids.append(source_id)
            if not answered:
                # Every query failed (likely transient): leave the section unsearched so a re-run retries it.
                continue
            if not source_ids:
                errors.append(ErrorRecord(node=NODE_NAME, message=f"[{section.id}] no sources found"))
            section_sources[section.id] = SectionSources(queries=queries, source_ids=source_ids)

        update: dict[str, Any] = {}
        if section_sources:
            update["section_sources"] = section_sources
        if registry.new:
            update["sources"] = registry.new
            update["version"] = 1  # new sources are report content
        if errors:
            update["errors"] = errors
        return update

    return search


search = make_search_node()
