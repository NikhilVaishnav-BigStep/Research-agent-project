# T011: Citation parser, reference list & Markdown report

**Ticket:** T011. Map `[S#]` to sources, build the reference list, compile sections in outline order.
**Done when (confirmed default):** `[S#]` markers map to real sources; the reference list
holds only cited sources, numbered in first-citation order; the Markdown report's
sections follow the outline order; `PLANNED` sections and unknown markers never reach
the output.
**Depends on:** T010 (writer node: claims carry inline `[S#]` markers + `source_ids`).
**Blocks:** T014 (verify uses the parser to remove unsupported citations from claim text).

## Goal

Brief step 5, "Cite: every factual claim must link to a source. Include a final
reference list", and the deliverable "a compiled report with sections, inline
citations, and a reference list".

## Design

### `core/citations.py` (new): the one citation parser

* `marker_pattern(ids=None)`: regex for `[ID]` / `[ID, ID]` markers. An ID is one of
  `ids` (any format, matched literally) or a generic ID (`S<n>`, `src_<hex>`). Moved
  here from the writer, which now imports it, so the writer, the renderer and verify
  all read markers the same way.
* `find_citations(text, ids=None)`: cited IDs in order of first appearance.
* `rewrite_citations(text, fn, ids=None)`: replace each marker by `fn(ids)`. An empty
  result removes the marker and tidies the space it leaves before punctuation.
  Writer (drop unknown IDs), renderer (renumber) and verify (drop unsupported IDs) use it.

### `agents/research/compile.py` (new): state → `core.models.Report`

* `compile_report(state)`: sections in **outline order** (sections missing from the
  outline follow in state order); only sections that are not `PLANNED` and have
  claims; `sources` = only the cited sources. A claim citing an ID missing from
  `state["sources"]` makes `Report` raise: that is a bug upstream, never papered over.

### `core/markdown.py` (new): `Report` → Markdown

* `render_markdown(report)`: `# topic`, one `## title` per section, one paragraph per
  claim, then `## References`.
* Inline markers are renumbered `[1]`, `[2, 3]` in first-citation order across the
  whole report. A claim keeps only markers for IDs in its `source_ids`; any cited ID
  without a marker in the text is appended at the end of the paragraph, so every
  citation is visible.
* Reference list: `1. [Title](url) (domain), retrieved YYYY-MM-DD`. It holds only
  sources cited in the rendered text, in the same numbering.
* Claim text, titles and the topic are plain text, so they are Markdown-escaped (no injected
  links, images, HTML or headings). URLs come only from `Source.url` (validated
  http(s)); `(`, `)`, `<`, `>` and spaces are percent-encoded so they cannot break out of the link.
* `report_markdown(state)` = `render_markdown(compile_report(state))`.

Not a graph node: the report is derived from state on demand (API/UI, eval), so a
section edit never leaves a stale compiled copy in state.

## Tests

`tests/test_citations.py`, `tests/test_compile_report.py`, `tests/test_markdown.py`:
outline order, PLANNED skipped, references only cited and numbered by first
citation, shared source numbered once, unknown/unbacked markers removed, missing
markers appended, escaping, URL encoding, writer behaviour unchanged.
