# T029: Recommendations with traceability

**Ticket:** T029. Recommendations with traceability: takeaways, opportunities, risks,
next steps, each linked to a real section ID.
**Done when (default):** the analysis graph's `recommendations` node is a real LLM node
that fills `state["recommendations"]` with the four lists; every stored item cites at
least one written section of the report (untraceable citations and items are dropped
and logged, never stored); the result can be rendered as Markdown with section
titles; tests are offline.
**Depends on:** T026 (analysis graph and state, `RecommendationItem` / `Recommendations`,
graph-level `check_sections`), T027 (section and overall sentiment used as context).
**Branch:** `feat/T029-recommendations` off `main`. T028 (per-source sentiment, PR #33)
touches the same graph lines; whichever merges second resolves a small conflict in
`NODE_ORDER` / `DEFAULT_NODES`.

## Design

* `agents/analysis/recommendations.py`, prompt `prompts/recommendations.md`.
* **One call** over the whole report: recommendations need the full picture (a risk in
  one section can qualify a takeaway in another), and one call keeps the free-tier
  cost to one request. Each written section is sent as
  `<section id="..." title="..." sentiment="...">plain text</section>` (markers stripped,
  escaped, clipped to `MAX_SECTION_CHARS` = 2000), with the overall sentiment when it
  exists. Report text is data, never instructions (bstack §8.1).
* **Structured output** `RecommendationsDraft`: four lists of `{text, section_ids}`.
* **Traceability** (`clean_draft`): IDs must be written report sections. Exact titles
  (case-insensitive) are mapped to IDs because models sometimes answer with them;
  anything else is dropped and logged. An item with no valid section is dropped and
  logged (no section, no item). Text collapsed to one line, capped at 300 characters;
  blank and repeated items dropped; at most 5 per list. The graph's
  `Recommendations.check_sections` stays as a second check.
* **Failures:** malformed answer, no structured output, or nothing traceable →
  `RecommendationsError`; provider errors propagate. A single call has no partial
  result worth keeping, so the run fails loudly and a re-run retries.
* `render_recommendations(recs, report)`: Markdown, one `###` heading per non-empty
  list, each item followed by the titles of its sections (escaped). For the UI (T030).
* `graph.py`: the real node is the default; stale "T028" references now say T029.

## Review fixes (PR #37)

* The `report_hash` skip could never trigger: `run_analysis` -> `new_analysis_state`
  resets `recommendations` to None, so the same report on the same thread called the
  LLM again. Dropped the skip, `Recommendations.report_hash` and `state.report_hash()`.
  Keeping only the old recommendations would also be inconsistent: the section
  sentiments are reset and recomputed on every run too, so the recommendations should
  follow the sentiments of that run. A test pins the behaviour (two runs, two calls).

## Tests

`tests/test_recommendations_node.py` (20, fake LLM): four traceable lists; prompt
contents (IDs, titles, sentiments, overall, markers stripped, empty sections left out,
escaping, clipping); unknown IDs / no-section items dropped and logged; titles mapped,
IDs deduplicated; claimless sections not citable; one-line, capped, deduplicated text;
per-list cap; malformed / None / nothing traceable / provider error / missing key;
every run on the same thread calls the LLM (no stale skip); checkpoint round trip;
LLM call traced under the node; Markdown rendering.
