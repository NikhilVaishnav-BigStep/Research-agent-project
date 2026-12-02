# ResearchPilot architecture

The architecture document for the project (brief, deliverable 3): agent graphs, state
design and the reasoning behind key decisions. Each module's ticket adds its own
section; per-ticket implementation notes live in [`docs/plan/`](plan/).

## System overview

```
  Streamlit UI (ui/) ──HTTP──▶ FastAPI (api/)
                                    │
                 ┌──────────────────┴───────────────────┐
                 │ /research/...                        │ /kb/{id}/ingest, /chat/{id}
                 ▼                                      ▼
  Research graph (agents/research/)        Knowledge base + chat (kb/)
  topic → cited Report                     Report → chunks → grounded answers
  (pauses for the user)
                 │
                 │ compile_report(state): one finished, verified Report
                 ▼ is the only hand-off
  Analysis graph (agents/analysis/)
  Report → sentiment + recommendations, runs straight through
  (called in-process with run_analysis() for now; API route and UI page in T030)

  Research, analysis and chat runs are tagged for LangSmith (core/tracing.py: module,
  version, topic, thread_id).
  eval/ scores research reports (citation validity, groundedness, coverage, structure)
  and system metrics (latency, tokens, cost, tool calls).
```

Shared foundations in `core/`: settings (`config.py`), the `Source` / `Claim` / `Section` /
`Report` models with structural citation integrity (`models.py`), swappable LLM and
search providers, citation parsing and Markdown rendering.

## Module 2: Analysis agent (sentiment and recommendations)

### Graph

```
  research state ──compile_report()──▶ Report
                                         │
                              new_analysis_state(report)
                                         │
          START ─▶ sentiment ─▶ recommendations ─▶ END
                   (T027)        (T029)
                   per-section   takeaways / opportunities /
                   + overall     risks / next steps, each
                   (LLM)         citing report section IDs (LLM)
```

* **sentiment** (`agents/analysis/sentiment.py`): one LLM call per written section,
  run in parallel, gives a label (positive / neutral / negative) and a short
  justification. One more call gives the overall label over those results, made only
  once every section has one.
* **recommendations** (`agents/analysis/recommendations.py`): one LLM call over the
  whole report and its sentiments. Each section's text is clipped to 2000 characters
  (`MAX_SECTION_CHARS`), so the call stays within free-tier limits; for very long
  sections the recommendations rest on the start of the section. Every item must cite real report section IDs; items
  that can't be traced are dropped and logged, and the graph checks the result again
  (`Recommendations.check_sections`).
* The node list is a plain `NODE_ORDER` tuple, so a new step such as per-source
  sentiment (T028) is one more entry, with no routing changes.

Entry point: `run_analysis(compile_report(research_state), thread_id=...)`, traced as
module `analysis` in LangSmith.

### State

| Analysis state (`AnalysisState`) | Research state (`ResearchState`), for comparison |
|---|---|
| `report`: the finished `Report` (input, read-only) | `topic`, `outline` |
| `section_sentiments`: by section ID | `sections`, `sources`, `section_sources` |
| `overall_sentiment` | `verification`, `rewrites` |
| `recommendations` | `feedback`, `changes`, `pending_change`, `version` |
| `errors` | `errors` |

Every analysis result points back into the `Report` by section ID. Nothing in the
analysis state refers to the research run's working data.

### Why analysis is a separate graph

The brief allows either a separate graph or nodes inside the research graph, and asks
for the choice to be justified. We chose **a separate graph** for these reasons:

1. **Different lifecycle.** The research graph is interactive and long-lived. It
   pauses for outline approval (T017), takes section-level change requests on the
   same thread (T018), and re-runs search → read → write → verify for just the
   affected sections. Analysis only makes sense on a *finished* report and runs
   straight through. Inside the research graph it would either run again after every
   edit, spending LLM calls on intermediate drafts, or need extra routing to skip it
   while the report is still changing. As a separate graph it runs when the user asks
   for it.
2. **A clean, narrow contract.** The only input is a `core.models.Report`, which is
   already verified and citation-checked by construction: a `Report` rejects claims
   citing unknown sources, and `compile_report` keeps only `VERIFIED` sections. The
   analysis can't see unverified drafts, rejected claims or search results, so it
   can't base a recommendation on text the verify step dropped. This supports the
   ground rule "no citation, no claim".
3. **Small, independent state.** `AnalysisState` has 5 fields; `ResearchState` has 12,
   for planning, verification and feedback routing. Keeping them apart means research
   state changes (T015 rewrites, T018 feedback) don't touch the analysis, and analysis
   changes (T028 per-source sentiment) don't touch the research checkpoints. Each graph
   has its own checkpoint serializer allowlist (`checkpoint_serde()`).
4. **Re-runnable on any report.** A report can be analysed again after an edit, and a
   saved report can be analysed without a live research thread. Each run starts from
   `new_analysis_state`, which resets earlier results on the thread, so stale
   sentiments of removed or edited sections never survive.
5. **Separate observability and evaluation.** Analysis runs are tagged `module:analysis`
   in LangSmith, so their latency, tokens and cost are measured apart from research
   runs. A prompt or model change in the analysis can be compared without re-running
   research (brief, Module 4: version comparison).
6. **Independent testing.** The graph runs on stub nodes (`agents/analysis/stubs.py`)
   from a hand-built `Report`, so its tests need no research run, LLM or network.

**Trade-offs we accepted:**

* **Two calls instead of one.** The caller runs research, then analysis, and stores
  the results separately. The hand-off is one function (`compile_report`), and the API
  and UI can show the report before the analysis exists.
* **Results can describe an older report.** If the report is edited after analysis,
  the stored results are out of date until analysis runs again. That is the price of
  not re-analysing every draft. The UI must offer a re-run instead of updating
  silently.
* **No shared checkpoint.** Research and analysis keep separate checkpoints, so
  linking an analysis to its research run is the caller's job. Use a **separate
  checkpointer** (its own SQLite file, built with
  `agents.analysis.state.checkpoint_serde()`) for analysis. Never run analysis on the
  research checkpointer with the research `thread_id`: `run_config` puts `thread_id`
  in `configurable`, which is the checkpoint key, so the analysis would overwrite the
  research thread. To link the two in traces, put the research ID in the trace
  metadata or give the analysis thread a derived ID (for example `<research id>:analysis`).

**Alternatives we rejected:**

* **Analysis nodes at the end of the research graph:** see points 1 and 3. Every
  feedback round would also have to decide whether to re-analyse.
* **A research-graph subgraph sharing the parent state:** same coupling, plus the
  analysis would see unverified working state.
* **Plain functions with no graph:** this loses checkpointing, per-node tracing,
  node overrides for tests, and an easy place to add steps (T028).

### Design rules inside the analysis graph

* **Traceability:** every recommendation item names at least one written section of
  the report, checked twice (`clean_draft`, then `Recommendations.check_sections`).
  Section sentiments are keyed by section ID.
* **Prompt safety:** report text is sent inside tags and escaped like the research
  prompts (`agents/research/prompting.py`), so report content can't act as
  instructions.
* **Fail loudly, keep what works:** one section's failed sentiment is logged and that
  section is left without one. There is no retry inside the run (the LLM SDKs already
  retry 429s and 5xx); the next analysis run analyses it again, and until then the
  overall sentiment is not computed, so it never describes part of the report. The run
  fails if every section fails, if the recommendations answer is malformed, or if
  nothing in it can be traced.
* **Swappable providers:** both nodes use `core.llm.get_llm`, so the model follows
  `LLM_PROVIDER` like the rest of the system.
