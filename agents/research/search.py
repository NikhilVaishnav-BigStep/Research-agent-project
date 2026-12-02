"""Search node: per-section web queries -> sources with stable IDs (S1, S2, ...).

For every outline section that still needs sources, the node runs
QUERIES_PER_SECTION web searches, turns the hits into `Source`s and records the
queries and source IDs under `section_sources[section_id]`, so later nodes can
read and write each section from its own sources.

Queries (`query_candidates`, no LLM call) come from the section title, then its
subtopics, then its description, then a generic "<title> overview" fallback, each
anchored to the topic. So every section gets at least QUERIES_PER_SECTION queries
even when an outline edit left it without subtopics or description.

Minimum sources: each section should end with MIN_SOURCES_PER_SECTION unique
sources. If the first queries find fewer, the node runs further candidates, up to
MAX_QUERIES_PER_SECTION in total. A section that still falls short is logged to
`errors` and stays incomplete (see re-searching below).

Source IDs:

* `S1`, `S2`, ... in first-seen order (outline order, then query order, then rank).
* URLs are de-duplicated with `normalize_url`, within and across sections; a page
  found for two sections keeps one ID and is listed under both.
* Stable across runs: a URL already in `state["sources"]` keeps its ID and new
  URLs continue from the highest existing `S<n>`, so re-searching one section
  never renumbers sources that other sections cite.

Re-searching: a section counts as done once its entry lists at least
MIN_SOURCES_PER_SECTION sources. Sections without an entry, or with fewer sources
(empty results, failed queries), are searched again on the next run; the new
results are added to the ones already found, so their IDs stay the same. To
search a complete section again, delete its entry
(`{"section_sources": {id: None}}`).

Change flows (T019): when the state's `pending_change` targets a section (the
section-level update subgraph sets it, agents/research/feedback.py), that section is
searched with the flow's queries instead (`change_flows.flow_queries`): add_subtopic
and expand_section add to the sources it already has (new finds listed first); replace_sources searches it
afresh and skips the weak sources being replaced and pages on low-trust sites.

A query whose providers all fail (`SearchError`) is logged to `errors` and the
run continues. Missing search configuration (`ConfigError`) and bugs propagate.
"""

import logging
import re
from collections.abc import Callable
from typing import Any

from agents.research import change_flows
from agents.research.state import ErrorRecord, OutlineSection, ResearchState, SectionSources
from core.models import Source, normalize_url
from tools import search as search_tool
from tools.search import SearchError, SearchResult

logger = logging.getLogger(__name__)

NODE_NAME = "search"
QUERIES_PER_SECTION = 2  # always run per section
MIN_SOURCES_PER_SECTION = 3  # done-when: >= 3 unique sources per section
MAX_QUERIES_PER_SECTION = 4  # extra queries stop here even if the minimum is not met
RESULTS_PER_QUERY = 5
MAX_QUERY_CHARS = 300  # Tavily rejects very long queries
SOURCE_ID_PREFIX = "S"
_SOURCE_ID_RE = re.compile(rf"{SOURCE_ID_PREFIX}(\d+)")

SearchFn = Callable[[str, int], list[SearchResult]]


def _clean(text: str) -> str:
    return " ".join(text.split())


def truncate_query(query: str, limit: int = MAX_QUERY_CHARS) -> str:
    """Cut at a word boundary so the query stays under `limit` characters."""
    if len(query) <= limit:
        return query
    cut = query[:limit]
    return cut.rsplit(" ", 1)[0] if " " in cut else cut


def with_topic(topic: str, text: str) -> str:
    """Prefix `text` with the topic unless it already mentions it."""
    return text if topic.casefold() in text.casefold() else f"{topic} {text}"


def query_candidates(topic: str, section: OutlineSection) -> list[str]:
    """Every distinct query for one section, best first: the title, the subtopics,
    the description, then a generic "<title> overview" fallback, each anchored to
    the topic. Always at least two."""
    topic = _clean(topic)
    texts = [section.title, *section.subtopics, section.description, f"{section.title} overview"]
    queries: list[str] = []
    seen: set[str] = set()
    for raw in texts:
        text = _clean(raw)
        if not text:
            continue
        query = truncate_query(with_topic(topic, text))
        key = query.casefold()
        if key not in seen:
            seen.add(key)
            queries.append(query)
    return queries


def build_queries(topic: str, section: OutlineSection, n: int = QUERIES_PER_SECTION) -> list[str]:
    """The first `n` of `query_candidates`."""
    return query_candidates(topic, section)[:n]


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


def _search_for_change(
    topic: str,
    section: OutlineSection,
    previous: SectionSources | None,
    change: Any,
    known: dict[str, Source],
    registry: SourceRegistry,
    run_query: Callable[[str, str], list[SearchResult]],
    errors: list[ErrorRecord],
    *,
    queries_per_section: int,
    min_sources: int,
    max_queries: int,
) -> SectionSources:
    """Search one section for a change flow (T019, see agents/research/change_flows.py).

    Append flows run every flow query (up to `max_queries`) and add the hits to the
    section's sources, new finds first. replace_sources starts from nothing, skips the excluded sources
    and low-trust pages without registering them, and stops like a normal search once
    it has `min_sources`.
    """
    replace = change.change_type == change_flows.REPLACE_TYPE
    excluded_urls = {
        normalize_url(str(known[sid].url))
        for sid in change_flows.excluded_sources(change, section.id)
        if sid in known
    }
    source_ids = [] if replace or previous is None else list(previous.source_ids)
    queries_run = [] if replace or previous is None else list(previous.queries)
    before = len(source_ids)
    queries = change_flows.flow_queries(topic, section, change, queries_run)[:max_queries]
    for ran, query in enumerate(queries):
        if replace and ran >= queries_per_section and len(source_ids) >= min_sources:
            break
        queries_run.append(query)
        for result in run_query(section.id, query):
            url = str(result.url)
            if replace and (normalize_url(url) in excluded_urls or change_flows.is_low_trust_url(url)):
                continue
            source_id = registry.add(result)
            if source_id not in source_ids:
                source_ids.append(source_id)
    added = len(source_ids) - before
    if not replace:
        # The change's new finds first, so the writer (which takes the first few) sees them.
        source_ids = source_ids[before:] + source_ids[:before]
    if replace and len(source_ids) < min_sources:
        message = f"[{section.id}] found {len(source_ids)} of {min_sources} replacement sources"
        errors.append(ErrorRecord(node=NODE_NAME, message=message))
    elif not replace and added == 0:
        errors.append(ErrorRecord(node=NODE_NAME, message=f"[{section.id}] the change found no new sources"))
    return SectionSources(queries=queries_run, source_ids=source_ids)


def _web_search(query: str, k: int) -> list[SearchResult]:
    """Default search: the configured provider chain. Looked up at call time so
    tests can replace it."""
    return search_tool.search(query, k)


def make_search_node(
    search_fn: SearchFn | None = None,
    *,
    queries_per_section: int = QUERIES_PER_SECTION,
    results_per_query: int = RESULTS_PER_QUERY,
    min_sources: int = MIN_SOURCES_PER_SECTION,
    max_queries: int = MAX_QUERIES_PER_SECTION,
):
    """Search node using `search_fn(query, k)` (default: `tools.search.search`).

    Each section runs `queries_per_section` queries, then more (up to `max_queries`)
    while it has fewer than `min_sources` unique sources.
    """
    if min(queries_per_section, results_per_query, min_sources) < 1:
        raise ValueError("queries_per_section, results_per_query and min_sources must be at least 1")
    if max_queries < queries_per_section:
        raise ValueError("max_queries must be at least queries_per_section")

    def search(state: ResearchState) -> dict[str, Any]:
        outline = state.get("outline")
        if outline is None:
            return {}
        run = search_fn or _web_search
        existing = state.get("section_sources") or {}
        known = state.get("sources") or {}
        registry = SourceRegistry(known)
        section_sources: dict[str, SectionSources] = {}
        errors: list[ErrorRecord] = []
        change = state.get("pending_change")

        def run_query(section_id: str, query: str) -> list[SearchResult]:
            try:
                return run(query, results_per_query)
            except SearchError as exc:
                logger.warning("Search failed for section %r, query %r: %s", section_id, query, exc)
                errors.append(ErrorRecord(node=NODE_NAME, message=f"[{section_id}] {exc}"))
                return []

        for section in outline.sections:
            previous = existing.get(section.id)
            if change_flows.targets_section(change, section.id):
                section_sources[section.id] = _search_for_change(
                    outline.topic, section, previous, change, known, registry, run_query, errors,
                    queries_per_section=queries_per_section, min_sources=min_sources, max_queries=max_queries,
                )
                continue
            if previous is not None and len(previous.source_ids) >= min_sources:
                continue  # done
            # Retrying an incomplete section keeps what it already found (stable IDs).
            source_ids = list(previous.source_ids) if previous else []
            queries_run = list(previous.queries) if previous else []
            ran = 0
            for query in query_candidates(outline.topic, section):
                if ran >= max_queries or (ran >= queries_per_section and len(source_ids) >= min_sources):
                    break
                ran += 1
                if query not in queries_run:
                    queries_run.append(query)
                try:
                    results = run(query, results_per_query)
                except SearchError as exc:
                    logger.warning("Search failed for section %r, query %r: %s", section.id, query, exc)
                    errors.append(ErrorRecord(node=NODE_NAME, message=f"[{section.id}] {exc}"))
                    continue
                for result in results:
                    source_id = registry.add(result)
                    if source_id not in source_ids:
                        source_ids.append(source_id)
            if len(source_ids) < min_sources:
                errors.append(
                    ErrorRecord(
                        node=NODE_NAME,
                        message=(
                            f"[{section.id}] found {len(source_ids)} of {min_sources} required unique "
                            "sources; the section will be searched again on the next run"
                        ),
                    )
                )
            section_sources[section.id] = SectionSources(queries=queries_run, source_ids=source_ids)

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
