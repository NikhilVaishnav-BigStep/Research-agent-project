# T029: Recommendations with traceability

**Ticket:** T029. Recommendations with traceability: takeaways, opportunities, risks,
next steps, each linked to a real section ID.
**Done when (default):** the analysis graph's `recommendations` node is a real LLM node
that fills `state["recommendations"]` with the four lists; every stored item cites at
least one written section of the report (untraceable citations and items are dropped
and logged, never stored); an unchanged report is not re-analysed and an edited one is;
the result can be rendered as Markdown with section titles; tests are offline.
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
* **Staleness:** `Recommendations.report_hash` = `report_hash(report)` (sha256 of topic
  + every written section's ID and `section_hash`). Same hash → no call; different or
  empty → redo. This complements the `Overwrite` reset in `new_analysis_state`
  (same lesson as the T027 review).
* `render_recommendations(recs, report)`: Markdown, one `###` heading per non-empty
  list, each item followed by the titles of its sections (escaped). For the UI (T030).
* `graph.py`: the real node is the default; stale "T028" references now say T029.

## Tests

`tests/test_recommendations_node.py` (22, fake LLM): four traceable lists + hash; prompt
contents (IDs, titles, sentiments, overall, markers stripped, empty sections left out,
escaping, clipping); unknown IDs / no-section items dropped and logged; titles mapped,
IDs deduplicated; claimless sections not citable; one-line, capped, deduplicated text;
per-list cap; malformed / None / nothing traceable / provider error / missing key;
same report skipped, edited report and hashless result redone; checkpoint round trip;
LLM call traced under the node; Markdown rendering.
