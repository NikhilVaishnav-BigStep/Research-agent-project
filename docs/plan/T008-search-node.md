# T008: Search node (per-section queries + source IDs)

**Ticket:** T008. Search node: per-section queries + source IDs.
**Done when:** 2 queries per section, URLs de-duplicated, stable source IDs assigned (`S1`, `S2`, ...).
**Depends on:** T005 (`tools/search.py`), T006 (`ResearchState`), T007 (planner / outline).
**Branch:** `feat/T008-search-node`

## Goal

Replace `stubs.search` in the research graph with a real node that, for every
section of the approved outline, runs two web searches, turns the hits into
`Source`s with short stable IDs, and records which sources belong to which
section so the reader (T009) and writer (T010) can work section by section.

## Design

### Queries (no LLM call)

`build_queries(topic, section, n=2)` builds queries deterministically from the
outline, in this order of preference:

1. `"{topic} {section title}"` (broad query for the section)
2. `"{topic} {subtopic}"` for each subtopic (the planner prompt already makes
   subtopics specific and searchable). The topic prefix is skipped when the
   subtopic already contains the topic.

Candidates are whitespace-normalized, de-duplicated case-insensitively, capped at
`MAX_QUERY_CHARS` (Tavily rejects very long queries) and the first `n` kept. The
planner guarantees at least one subtopic per section, so every section gets 2
queries. No LLM call keeps the node cheap, deterministic and testable; LLM query
rewriting can be added later behind the same function if quality needs it.

### Source IDs: `S1`, `S2`, ...

* IDs are assigned in first-seen order: outline section order, then query order,
  then result rank.
* URLs are de-duplicated with `core.models.normalize_url`, both within a section
  and across sections. The same page found for two sections keeps one ID and is
  listed under both sections.
* **Stable across re-runs:** before assigning, the node indexes the sources
  already in state by normalized URL. A known URL reuses its existing ID; new URLs
  continue from the highest existing `S<n>`. Re-searching one section (HITL edit)
  therefore never renumbers sources other sections already cite.
* `Source.id` is set explicitly (`SearchResult.to_source(source_id=...)`), so
  `Report`'s "sources key == source.id" integrity check keeps working. The
  `src_<sha1>` default in `core/models.py` is left untouched for other callers.

### State changes (`agents/research/state.py`)

* New model `SectionSources(queries: list[str], source_ids: list[str])`.
* New state field `section_sources: Annotated[dict[str, SectionSources], merge_by_id]`,
  keyed by section ID, so one section's search results can be replaced on their own.
* Added to `new_research_state`, `CHECKPOINT_TYPES` and the module docstring.
* The planner (real and stub) returns `section_sources=Overwrite({})`, so a replan
  drops search results for sections that no longer exist.

### Node behaviour (`agents/research/search.py`)

`make_search_node(search_fn=None, *, queries_per_section=2, results_per_query=5)`
returns the node; `search` is the default instance used by the graph.

* Searches only outline sections that have **no** `section_sources` entry yet.
  Running the node again is a no-op; deleting one section's entry
  (`{"section_sources": {"<id>": None}}`) re-searches just that section.
* `search_fn` defaults to `tools.search.search` (provider chain from config), so
  switching providers stays a config change.
* A query whose providers all fail (`SearchError`) is logged to `errors` and the
  node continues; a section that ends up with no sources is also logged. If
  *every* query of a section fails, the section is left without a
  `section_sources` entry so a re-run retries it (failures are usually transient
  rate limits / timeouts); an answered-but-empty search is recorded as done. Config
  errors (`ConfigError`, no provider configured) and bugs propagate.
* Returns `sources` (new sources only), `section_sources` (searched sections only),
  `errors`, and `version: 1` when new sources were added (sources are report content).

### Graph

`DEFAULT_NODES["search"]` becomes the real node. Graph tests that run without
network override it with `stubs.search`; `tests/conftest.py` also replaces the
node's default web search with an offline stub so no test can reach the network.

## Files

| File | Change |
|---|---|
| `agents/research/search.py` | New: `build_queries`, `make_search_node`, default `search` node |
| `agents/research/state.py` | `SectionSources`, `section_sources` field, checkpoint allowlist |
| `agents/research/planner.py`, `stubs.py` | Reset `section_sources` on (re)plan |
| `agents/research/graph.py` | Use the real search node |
| `tools/search.py` | `SearchResult.to_source(source_id="")` |
| `tests/test_search_node.py` | New tests (fake search function, no network) |
| `tests/conftest.py`, `tests/test_research_*.py` | Offline default, new state field |

## Tests

* 2 queries per section; topic prefix; de-duplicated queries; fallback when a section has one subtopic.
* IDs `S1..Sn` in first-seen order; duplicate URLs (incl. trailing slash / fragment / case) share an ID.
* Same URL across two sections: one source, listed under both.
* Re-run with existing sources: known URLs keep IDs, new ones continue numbering.
* Already-searched sections are skipped; deleting an entry re-searches only that section.
* `SearchError` on one query is logged and the other query still runs; empty sections logged;
  a section whose queries all failed is left unsearched and retried on the next run.
* `ConfigError` propagates; no outline returns no update.
* Full graph run (fake planner + fake search) produces sources and `section_sources`; checkpoint round-trip.

## Out of scope

Fetching/reading page content (T009), LLM query rewriting, parallel searches
(sequential keeps free-tier rate limits safe).
