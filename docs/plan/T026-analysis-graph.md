# T026: Analysis graph & state (separate graph)

**Ticket:** T026. Analysis graph & state: takes a finished report; defines its own state.
**Done when (confirmed default):** a separate LangGraph analysis graph
(`agents/analysis/`) takes a finished `Report` (`compile_report` output: verified
sections only) with its own `AnalysisState` (report, per-section sentiment, overall
sentiment, recommendations slot for T028, errors); nodes are overridable like the
research graph; it can be checkpointed; `run_analysis()` tags runs as module
`analysis`; the docs justify the separate graph (brief, Module 2); tests are offline.
**Blocks:** T027 (sentiment node), T028 (recommendations).
**Branch:** `feat/T026-analysis-graph` off `main`; T027 is stacked on it.

## Why a separate graph

The brief allows either and asks for a justification (also in `agents/analysis/graph.py`):

* Different input and lifecycle: research pauses for the user (outline approval,
  section edits); analysis starts from a finished report and runs straight through.
  Inside the research graph it would re-run on every section edit or need routing to
  skip it while the report still changes.
* Own small state: only the `Report` + results; research working data (outline,
  queries, verification verdicts) stays out, so both states evolve independently.
* Re-runnable on demand (after an edit, or on a saved report) via one
  `compile_report(state)` call.
* Separate LangSmith traces (`module:analysis`) for cost and quality.

## Design

* `agents/analysis/state.py`: `AnalysisState` = `report: Report`,
  `section_sentiments: dict[section_id, SectionSentiment]` (merged by ID),
  `overall_sentiment: OverallSentiment | None`, `recommendations: Recommendations | None`,
  `errors` (append-only, `ErrorRecord`). Labels are `Literal["positive", "neutral",
  "negative"]`; justifications are non-empty. `RecommendationItem` must name >= 1
  report section (traceable, brief). Reducers and `ErrorRecord` are reused from the
  research state. `new_analysis_state(report)` rejects a report with no written
  section. `checkpoint_serde()` allowlists the models.
* `agents/analysis/graph.py`: `NODE_ORDER = ("sentiment", "recommendations")`,
  `build_analysis_graph(nodes=None, *, checkpointer=None)`,
  `run_analysis(report, *, thread_id=None, graph=None)` with
  `run_config("analysis", topic=report.topic, ...)`.
* `agents/analysis/stubs.py`: offline placeholder nodes (neutral sentiment, empty
  recommendations) until T027/T028; also used by tests.

## Review fixes (PR #25)

* Re-running on the same thread kept stale results (`merge_by_id` kept the sentiment
  of a section an edit removed, and `errors` accumulated). `new_analysis_state` now
  returns `section_sentiments=Overwrite({})` and `errors=Overwrite([])`.
* `RecommendationItem.section_ids` are checked against the report:
  `Recommendations.check_sections(report)` raises on IDs that are not written sections,
  and `build_analysis_graph` wraps the recommendations node so its output is checked.

## Tests

`tests/test_analysis_graph.py`: state shape, empty-report rejection, model validation,
research -> analysis hand-off via `compile_report`, end-to-end with stubs (report
unchanged), order and overrides, unknown node names, merge by ID, LangSmith tags,
checkpoint and serde round trips, same-thread re-run drops stale results, recommendation
section IDs validated (model and graph), recommendations node still receives the config.
