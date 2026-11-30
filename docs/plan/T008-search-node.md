# T008: Search node (per-section queries + source IDs)

**Ticket:** T008. Search node: per-section queries + source IDs.
**Done when:** 2 queries per section, ≥3 unique sources per section, URLs de-duplicated, stable source IDs
assigned (`S1`, `S2`, ...).

> Review on PR #11 (Tanishq): the ≥3-sources criterion was missing from this plan, sections without
> subtopics got only 1 query, and empty-result sections were never retried. All three are addressed below.
**Depends on:** T005 (`tools/search.py`), T006 (`ResearchState`), T007 (planner / outline).
**Branch:** `feat/T008-search-node`

## Goal

Replace `stubs.search` in the research graph with a real node that, for every
section of the approved outline, runs two web searches, turns the hits into
`Source`s with short stable IDs, and records which sources belong to which
section so the reader (T009) and writer (T010) can work section by section.

## Design

### Queries (no LLM call)

`query_candidates(topic, section)` lists every distinct query for a section, best
first: the section title, its subtopics, its description, then a generic
`"<title> overview"`. Each is anchored to the topic (skipped when the text already
contains it), whitespace-normalized, de-duplicated case-insensitively and capped
at `MAX_QUERY_CHARS`. Because of the description and overview fallbacks, a section
left with no subtopics by an outline edit (T017) still gets 2 queries.
`build_queries(topic, section, n)` returns the first `n`.

### Minimum sources per section

* `QUERIES_PER_SECTION = 2` queries always run.
* While a section has fewer than `MIN_SOURCES_PER_SECTION = 3` unique sources, the
  next candidates run too, up to `MAX_QUERIES_PER_SECTION = 4` in total.
* If it still falls short, `errors` gets
  `[<section>] found N of 3 required unique sources; ...` and the section stays
  incomplete (see below). A source shared with another section counts for both.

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

* A section is **done** once its `section_sources` entry lists ≥ 3 sources; done
  sections are skipped, so running the node again is cheap.
* Sections with no entry, or with fewer than 3 sources (empty results, failed
  queries), are searched again on the next run. Earlier sources and queries are
  kept and extended, so their IDs stay the same. Deleting a complete section's
  entry (`{"section_sources": {"<id>": None}}`) forces a re-search of just that section.
* `search_fn` defaults to `tools.search.search` (provider chain from config), so
  switching providers stays a config change.
* A query whose providers all fail (`SearchError`) is logged to `errors` and the
  node continues with the next query. Config errors (`ConfigError`, no provider
  configured) and bugs propagate.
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

* Queries: title then subtopic; topic prefix not repeated; duplicates/blanks
  skipped; description fallback, then overview fallback (always 2); truncation.
* IDs `S1..Sn` in first-seen order; duplicate URLs (trailing slash / fragment /
  case) share an ID; a URL found for two sections is one source listed under both;
  known URLs keep their IDs across runs.
* Minimum: extra queries until 3 unique sources; both base queries always run;
  shortfall logged after 4 queries; stops when candidates run out; shared sources
  count for both sections.
* Retries: complete sections skipped; empty-result and all-failed sections are
  searched again on the next run; a retry keeps earlier sources and IDs.
* `SearchError` on one query is logged and the others still run; `ConfigError`
  propagates; invalid arguments rejected.
* Graph: real node by default; search results per section; HITL re-search of one
  section; replan clears `section_sources`; checkpoint round-trip; an edited
  outline (T017) is searched section by section.

## Out of scope

Fetching/reading page content (T009), LLM query rewriting, parallel searches
(sequential keeps free-tier rate limits safe).
