# ResearchPilot architecture

The architecture document for the project (brief, deliverable 3): agent graphs, state
design and the reasoning behind key decisions, for all four modules. Each module's
ticket adds its own section; per-ticket implementation notes live in
[`docs/plan/`](plan/).

The graph diagrams below (`mermaid` blocks) are generated from the compiled LangGraph
graphs by `uv run python -m agents.diagrams --write`, and
`tests/test_architecture_doc.py` fails when one no longer matches the code. The other
diagrams are drawn by hand; the same test checks the state tables and the node table
against the code, and that every repo file path this document mentions exists.

Contents: [System overview](#system-overview) ·
[Shared foundations](#shared-foundations-core) ·
[Module 1: Research agent](#module-1-research-and-report-agent) ·
[Module 2: Analysis agent](#module-2-analysis-agent-sentiment-and-recommendations) ·
[Module 3: Knowledge base and chatbot](#module-3-knowledge-base-and-chatbot) ·
[Module 4: Evaluation and observability](#module-4-evaluation-and-observability) ·
[API and UI](#api-and-ui)

## System overview

```
  Web UI (ui/) ──HTTP──▶ FastAPI (api/)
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

## Shared foundations (`core/`)

Every module builds on the same few pieces, so the ground rules of the brief ("no
citation, no claim", "never fabricate sources", swappable providers) are enforced in
one place:

| Piece | What it guarantees |
|---|---|
| `core/models.py`: `Source`, `Claim`, `Section`, `Report` | A `Claim` cites at least one source ID; a `Report` rejects claims citing IDs it doesn't hold. Source IDs are stable (`S1`, `S2`, ... from search; `src_<sha1>` by default) and section IDs are slugs of titles, so one section can be replaced alone (`Report.replace_section`). |
| `core/config.py`: `get_settings()` | The only configuration entry point (`.env` + environment). API keys are secrets, read with `api_key_for(provider)`. |
| `core/llm.py`: `get_llm()` and `tools/search.py`: `search()` | Providers are chosen by config (Groq or Gemini; Tavily then ddgs as a fallback chain), imported lazily, and never instantiated anywhere else. |
| `core/citations.py`, `core/markdown.py` | The one parser for inline `[S1]` markers, and the renderer that numbers them and writes the reference list from cited sources only. |
| `core/tracing.py`: `run_config()` | Tags every top-level run for LangSmith with `module`, `version`, `topic` and `thread_id`. |
| `tools/fetch.py`, `tools/cache.py` | Page fetching restricted to public hosts, and a SQLite disk cache for searches and pages (7 days by default) that saves free-tier quota. |

## Module 1: Research and report agent

The user gives a topic. The agent plans an outline, waits for the user to approve or
edit it, then searches, reads, writes and verifies each section. Unsupported claims get
one rewrite, then are dropped. After the report is finished, the user can ask for
section-level changes, and only the affected sections are redone.

### Research graph

<!-- diagram:research -->
```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	planner(planner)
	search(search)
	reader(reader)
	writer(writer)
	verify(verify)
	approve_outline(approve_outline)
	request_rewrites(request_rewrites)
	route_feedback(route_feedback)
	update_sections(update_sections)
	__end__([<p>__end__</p>]):::last
	__start__ -.-> planner;
	__start__ -.-> route_feedback;
	approve_outline --> search;
	planner --> approve_outline;
	reader --> writer;
	request_rewrites -.-> __end__;
	request_rewrites -.-> writer;
	route_feedback -.-> __end__;
	route_feedback -.-> update_sections;
	search --> reader;
	update_sections --> route_feedback;
	verify --> request_rewrites;
	writer --> verify;
	route_feedback -.-> route_feedback;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```
<!-- /diagram:research -->

Solid arrows are fixed edges, dotted ones are routing decisions. `START` goes to the
planner for a new run, or to `route_feedback` when a finished report has unhandled
feedback (see below). This is the graph the API runs; without `outline_approval` the
`approve_outline` step is left out and the planner goes straight to search.

| Node | Ticket | What it does | LLM |
|---|---|---|---|
| `planner` | T007 | Topic → outline of 4-6 non-overlapping sections with subtopics (structured output). Tried up to 3 times on unusable output. | yes |
| `approve_outline` | T017 | `interrupt()`: the run pauses until the user approves or edits the outline (add, remove, rename, reorder). An invalid decision pauses again with the error. | no |
| `search` | T008 | For each section, 2 to 4 queries (title, subtopics, description, overview), 5 results each, until it has 3 unique sources. Source IDs are reused for known URLs. | no |
| `reader` | T009 | Fetches every found page (8 in parallel) and stores its main text (trimmed to 6,000 characters) on the `Source`. Unreadable pages are logged and stay empty. | no |
| `writer` | T010 | Drafts each planned section from its readable sources only (at most 6), 2 sections in parallel. Every paragraph becomes a `Claim` cited by inline `[S#]` markers; paragraphs with a URL or no valid marker are dropped. | yes |
| `verify` | T014 | One call per drafted section (2 in parallel): for every claim and cited source, is it supported? Only fully supported claims are kept, unsupported citations are removed, and every verdict is stored with a reason. | yes |
| `request_rewrites` | T015 | The verify loop: sections with rejected claims go back to the writer once, with verify's reasons. Verify checks only the corrected claims; what it still rejects is dropped and logged. | no |
| `route_feedback` | T018 | Classifies a change request on the finished report and finds its target sections. | yes |
| `update_sections` | T018, T019 | Runs the section-level update subgraph on the target sections only, then merges them back. | no |

A section moves through three statuses, and only `VERIFIED` sections reach the report
(`agents/research/compile.py`):

```mermaid
stateDiagram-v2
    [*] --> planned: planner / outline edit
    planned --> drafted: writer (cited paragraphs)
    drafted --> verified: verify keeps supported claims
    drafted --> planned: verify drops every claim
    drafted --> drafted: verify call failed (retried later)
    verified --> drafted: verify loop rewrite (kept + corrected claims)
    drafted --> verified: re-check failed, gate restores the kept claims
    drafted --> planned: re-check failed and nothing was kept
```

During a section update (below) these transitions happen on the update subgraph's copy
of the target: `replace_sources` starts it again from `planned`; an add/expand change
appends to a verified target, and gives a target that isn't verified (e.g. its verify
call failed) a normal first draft from `planned`, so its unchecked claims are never
kept. The main state's section keeps its verified version and is replaced only
if the copy comes back verified and changed.

### Section-level updates (human-in-the-loop feedback)

`submit_feedback(graph, thread_id, instruction)` (`agents/research/feedback.py`)
appends a `Feedback` entry to a finished run's thread, and the graph routes it. The API
exposes it as `POST /research/{id}/feedback` (T020); the UI panel for it is T021.

1. **`route_feedback`** asks the LLM to classify the request as `add_subtopic`,
   `expand_section`, `replace_sources` or `unsupported`, and to name the target sections
   by number in report order ("section 3"). An unsupported or unclassifiable request is
   recorded and changes nothing.
2. **`update_sections`** runs this subgraph on a sub-state holding **only the target
   sections**, plus all sources (so new sources continue the `S<n>` numbering):

<!-- diagram:section-update -->
```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	search(search)
	reader(reader)
	writer(writer)
	verify(verify)
	request_rewrites(request_rewrites)
	__end__([<p>__end__</p>]):::last
	__start__ --> search;
	reader --> writer;
	request_rewrites -.-> __end__;
	request_rewrites -.-> writer;
	search --> reader;
	verify --> request_rewrites;
	writer --> verify;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```
<!-- /diagram:section-update -->

The subgraph uses the same node functions as the main graph. Other sections are not in
its state, so nothing can re-search, rewrite or re-verify them. Only the targets are
merged back; a target that comes back unverified or unchanged keeps its previous
version, and `version` goes up by one per change request that updated a section.

Each change type has its own flow (`agents/research/change_flows.py`, T019):

| Change | Search | Writer | Verify |
|---|---|---|---|
| `add_subtopic` ("Add a subtopic on government policy") | The subtopic's queries, new finds first | Appends 1-3 paragraphs on it after the kept ones (`prompts/extend.md`) | Checks only the new paragraphs; the subtopic joins the section's outline entry |
| `expand_section` ("Make section 3 more detailed") | Queries the section hasn't run yet, plus two depth queries | Appends paragraphs that add detail | Checks only the new paragraphs |
| `replace_sources` ("Replace the weak sources in section 2") | Searched afresh without the weak sources (cited sources on low-trust sites from the `LOW_TRUST_DOMAINS` setting, with thin page text, or rejected by verify; if none qualify, every cited source; plus sources verify rejected earlier) or other low-trust pages | Rewrites the section from scratch | Checks everything |

### Research state

`ResearchState` (`agents/research/state.py`) is a `TypedDict`. Each field's reducer
decides how a node's partial update is merged, which is what makes section-level work
safe:

| Field | Reducer | Holds |
|---|---|---|
| `topic`, `outline` | last value | The topic and the approved outline (section order). |
| `sections` | `merge_by_id` | `Section`s by ID: title, status, claims. |
| `sources` | `merge_by_id` | Every `Source` by ID, with its page text. |
| `section_sources` | `merge_by_id` | Per section: the queries run and the source IDs found. |
| `verification` | `merge_by_id` | Per section: verify's verdict and reason for every claim, all rounds (`attempt`). |
| `rewrites` | `merge_by_id` | Per section: the verify loop's rewrite request (rejected and kept claims, attempt). |
| `feedback` | `append_items` | The user's change requests. |
| `changes` | `append_items` | How each request was handled: type, targets, status, updated and kept sections. |
| `pending_change` | last value | The change request whose update is in progress. |
| `version` | `add_version` | Report content version: nodes return an increment, never a total. |
| `errors` | `append_items` | Recoverable failures as `ErrorRecord(node, message)`; most messages start with the section (or source) ID they concern. |

* **Planning replaces, everything else merges.** The planner and an outline edit
  return `Overwrite(...)` for the section-keyed fields, `feedback` and `changes`, and
  reset `pending_change`, because a new plan is a new report. Every other node returns only the entries it changed, so
  two nodes editing different sections in one step can't overwrite each other.
* **`None` deletes an entry** in `merge_by_id`; a section update uses it to start a
  section's sources and verdicts afresh.
* **Checkpointing:** a SQLite checkpointer (`agents/research/checkpoint.py`,
  `CHECKPOINT_DB`) stores every step, so a paused run survives a restart and a failed
  step can be resumed. Its serializer allowlists exactly the models in the state
  (`checkpoint_serde()`).

### Key decisions and trade-offs

* **Citation structure, then citation support.** The writer guarantees structure (every
  kept paragraph cites a source it was given, with no URL); verify checks that the
  source actually supports the text. Keeping the two apart lets the version
  comparison (T045, `eval/versions.py`) measure what verify adds. *Trade-off:* one more LLM call per section.
* **One rewrite, then drop.** A rejected claim gets one chance to come back supported;
  after that it is dropped and logged. Verify judges only corrected claims, so a claim
  it already accepted can't be lost to a different verdict on a second look. *Trade-off:*
  some recoverable content is lost rather than spending more calls.
* **Updates run on a sub-state.** Section independence is structural (other sections
  aren't in the state) rather than a filter every node must remember. *Trade-off:* the
  update node merges results back field by field.
* **Fail loudly, keep what works.** A failed LLM call in one section is logged and that
  section is retried on the next run. The writer fails the run only when every first
  draft failed, and verify only when every section failed on a run's first pass.
  Provider errors in the feedback router or a change flow propagate, so the update can
  be resumed. LLM rate limits and timeouts are retried with backoff by the SDK
  (`LLM_MAX_RETRIES`), and search rate limits by `tools/search.py` with `core/retry.py`
  (`SEARCH_MAX_RETRIES`), not again by the graph, so attempts don't multiply.
* **Prompt injection.** Page text, titles and model output go into prompts inside tags,
  with `<`, `>` (and `"` in attributes) escaped (`agents/research/prompting.py`), so
  fetched text can't close its tag or forge another source, and every system prompt
  tells the model that tag contents are data, not instructions. This limits injection;
  it can't rule out a model following text it was told to ignore, which is one reason
  verify checks every claim against its sources.
* **Parallel calls stay traced.** Sections are written and verified, and pages read, on
  LangChain's `ContextThreadPoolExecutor`, so the calls stay inside the run's LangSmith
  trace and are counted by the system metrics.
* **Outline approval is opt-in** (`outline_approval=True`, which needs a checkpointer),
  so scripts and evaluation runs can go straight through.

## Module 2: Analysis agent (sentiment and recommendations)

### Graph

```
  research state ──compile_report()──▶ Report
                                         │
                              new_analysis_state(report)
                                         │
          START ─▶ sentiment ─▶ source_sentiment ─▶ recommendations ─▶ END
                   (T027)        (T028)               (T029)
                   per-section   per cited source     takeaways / opportunities /
                   + overall     (local Hugging Face  risks / next steps, each
                   (LLM)         model, no LLM)       citing report section IDs (LLM)
```

* **sentiment** (`agents/analysis/sentiment.py`): one LLM call per written section,
  run in parallel, gives a label (positive / neutral / negative) and a short
  justification. One more call gives the overall label over those results, made only
  once every section has one.
* **source_sentiment** (`agents/analysis/source_sentiment.py`): splits each cited
  source's page text into passages, classifies them with a local Hugging Face model
  (`HF_SENTIMENT_MODEL`, default cardiffnlp, ~500 MB download on first use, CPU) and
  averages them into one label and score set per source. No LLM call; skipped entirely
  with `SOURCE_SENTIMENT_ENABLED=false`. Results are keyed by source ID and record the
  model, so switching models re-classifies.
* **recommendations** (`agents/analysis/recommendations.py`): one LLM call over the
  whole report and its sentiments. Each section's text is clipped to 2000 characters
  (`MAX_SECTION_CHARS`), so the call stays within free-tier limits; for very long
  sections the recommendations rest on the start of the section. Every item must cite real report section IDs; items
  that can't be traced are dropped and logged, and the graph checks the result again
  (`Recommendations.check_sections`).
* The node list is a plain `NODE_ORDER` tuple, so a new step is one more entry, with
  no routing changes (per-source sentiment, T028, was added this way).

The compiled graph, generated from the code:

<!-- diagram:analysis -->
```mermaid
---
config:
  flowchart:
    curve: linear
---
graph TD;
	__start__([<p>__start__</p>]):::first
	sentiment(sentiment)
	source_sentiment(source_sentiment)
	recommendations(recommendations)
	__end__([<p>__end__</p>]):::last
	__start__ --> sentiment;
	sentiment --> source_sentiment;
	source_sentiment --> recommendations;
	recommendations --> __end__;
	classDef default fill:#f2f0ff,line-height:1.2
	classDef first fill-opacity:0
	classDef last fill:#bfb6fc
```
<!-- /diagram:analysis -->

Entry point: `run_analysis(compile_report(research_state), thread_id=...)`, traced as
module `analysis` in LangSmith.

### State

| Analysis state (`AnalysisState`) | Research state (`ResearchState`), for comparison |
|---|---|
| `report`: the finished `Report` (input, read-only) | `topic`, `outline` |
| `section_sentiments`: by section ID | `sections`, `sources`, `section_sources` |
| `overall_sentiment` | `verification`, `rewrites` |
| `source_sentiments`: by source ID (cited sources only) | |
| `recommendations` | `feedback`, `changes`, `pending_change`, `version` |
| `errors` | `errors` |

Every analysis result points back into the `Report`, by section ID (or, for source
sentiments, by the ID of a source the report cites). Nothing in the analysis state
refers to the research run's working data.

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
3. **Small, independent state.** `AnalysisState` holds only the report and the
   analysis results; `ResearchState` also carries planning, verification and feedback
   routing (both tables above list every field, checked against the code). Keeping them apart means research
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

## Module 3: Knowledge base and chatbot

The finished report is ingested into a vector store, and a chatbot answers questions
from it, citing the section and sources of every answer, or saying it doesn't know.
This module is a pipeline of functions rather than a LangGraph graph: each chat turn is
a fixed sequence with no branching or pausing, and conversation memory is a small
SQLite table.

```mermaid
flowchart LR
    subgraph ingest ["Ingest: POST /kb/{id}/ingest"]
        R[Report, verified sections only] --> C["chunk_report<br/>kb/chunker.py"]
        C --> E["get_embeddings<br/>kb/embeddings.py"]
        E --> S[("Chroma collection<br/>per report<br/>kb/store.py")]
    end
    subgraph chat ["Chat turn: POST /chat/{id}"]
        Q[Question] --> W["rewrite_question<br/>(follow-ups only)<br/>kb/chat.py"]
        H[("Session history<br/>kb/sessions.py")] --> W
        W --> T["retrieve<br/>top-k above min score<br/>kb/retriever.py"]
        S --> T
        T --> A["answer_from_chunks<br/>kb/answer.py"]
        A --> O["Answer with citations<br/>or I don't know"]
        O --> H
    end
```

* **Chunks keep their provenance.** `kb/chunker.py` chunks the `Report` model, not the
  rendered Markdown: claims are packed whole up to 1,200 characters (a longer claim is
  split at sentence ends, each piece keeping its sources), a chunk never crosses sections, and each one stores its section ID and title and the source IDs and
  URLs its own claims cite (brief §8). Chunk IDs are `<section_id>#<n>`, so an edited
  section replaces only its own chunks.
* **Swappable embeddings.** `get_embeddings()` follows the provider pattern
  (`EMBEDDINGS_PROVIDER`: local bge-small by default, or Gemini). The collection
  records the model it was built with; searching with another model is refused until
  the report is ingested again.
* **One collection per report**, replaced on re-ingest through a staging collection: a
  failed embedding or write leaves the old version in place (only a crash between
  deleting the old collection and renaming the new one leaves none).
* **"I don't know" before the LLM.** The retriever returns only chunks above
  `RETRIEVER_MIN_SCORE` (cosine similarity); with none, the answer is "I don't know" and
  no LLM call is made. Otherwise the LLM sees only the retrieved passages and must cite
  them; uncited paragraphs are dropped, and citations are built from the chunks, never
  from model text.
* **Follow-ups.** A session is bound to one report. A follow-up ("And in 2024?") is
  rewritten into a standalone question from the last `CHAT_HISTORY_TURNS` turns before
  retrieval; the first question is used as is.

*Trade-offs:* a fixed pipeline is simpler to test and trace than an agent that decides
when to retrieve, at the cost of always retrieving. The score threshold depends on the
embeddings model and must be tuned again if the model changes.

## Module 4: Evaluation and observability

The system is scored on a fixed test set and runs are traced in LangSmith, so versions
can be compared on the same topics. The metrics exist as functions; the eval runner
(T044, `uv run python -m eval.run --version <name>`) applies them to every topic in one
command.

| Metric | Brief | Where | How |
|---|---|---|---|
| Test set | 10-15 topics | `eval/test_set.json` (T039) | 12 topics, each with expected aspects and chatbot questions (answerable and unanswerable). |
| Citation validity | Report quality | `eval/citation_metrics.py` (T040) | Per (claim, source) pair: the URL exists, and an LLM judge says the source supports the claim. 0-1 score plus failing citations. |
| Groundedness | Report quality | `eval/citation_metrics.py` (T040) | Share of claims fully backed by their cited passages (LLM judge); the hallucination rate is 1 - score. |
| Coverage | Report quality | `eval/report_metrics.py` (T041) | LLM judge: which expected aspects the report covers. |
| Source diversity | Report quality | `eval/report_metrics.py` (T041) | Normalized entropy of cited domains; flags a report where one domain supplies over 40% of sources. |
| Structure & readability | Report quality | `eval/report_metrics.py` (T041) | LLM judge with a 1-5 rubric for clarity, organization and flow. |
| Faithfulness, answer relevancy, context precision and recall | Chatbot | `eval/chatbot_metrics.py` (T042) | RAGAS over the chatbot's answers to the test set's questions, against reference answers an LLM judge writes from the report. Needs the optional `eval` dependency group. Answer metrics only where the bot answered; context metrics on every question the report covers. |
| Correct- and false-refusal rates | Chatbot | `eval/chatbot_metrics.py` (T042) | "I don't know" accuracy: declined / should decline, and declined / should answer. An "answerable" question the report doesn't cover counts as should decline. |
| Latency, tokens, cost, tool and search calls | System | `eval/system_metrics.py` (T043) | Read per run from LangSmith by its `thread_id` metadata, saved to `eval/results/system_metrics.csv`. |

* **Runs are tagged.** With `LANGSMITH_TRACING` on, `core/tracing.py` tags top-level
  runs with `module` (`research`, `analysis`, `chatbot` or `eval`), `version`, `topic`
  and `thread_id`, and child runs (nodes, LLM calls, searches, page reads) inherit it.
  A chat turn uses its session ID as `thread_id`, so chat appears apart from the
  research thread; ingestion is not tagged.
* **Judges are separate from the agents.** The citation judge is not the verify node's
  prompt, so it can grade a report produced without verify, and a report isn't graded
  by the prompt that filtered it. This is what makes the with/without-verify version
  comparison (T045) meaningful.
* **Version comparison (T045):** `eval/versions.py` defines the two versions the brief
  suggests, `with-verify` (the system as it ships) and `without-verify` (the verify node
  replaced by `skip_verify`, which passes drafted sections through unchecked), as node
  overrides on the same research graph. `eval/compare.py` compares two results files:
  a table with every metric (means over the topics both versions ran, the difference,
  and which version is better), Mermaid charts, a per-topic table and a findings
  summary (`uv run python -m eval.compare A.csv B.csv`). `metric_row` fixes the
  results columns, so the runner and the comparison agree on names.
* **Eval runner (T044):** `eval/run.py` runs every test topic through one version,
  computes every metric (citation, report, chatbot and system) and appends one row per
  topic to `eval/results/<version>.csv` as each topic finishes. A failed topic is written
  with `status=error` and the run goes on; the comparison ignores error rows, so a failed
  rerun never replaces a good result. The LLM, embeddings, RAGAS and the results file are
  checked before the first topic, and the disk cache is off by default, so the version run
  second doesn't reuse the first one's searches and page reads (which would skew latency).

*Trade-off:* LLM-as-judge metrics cost calls and vary a little between runs; the judges
run at temperature 0 and use fixed rubrics to keep that small.

## API and UI

```
  Web UI (ui/index.html)  ──HTTP──▶  FastAPI (api/main.py)  ──▶  research graph, kb
  pages: Research, Report,           runs: api/runs.py (ResearchRuns)
  Analysis, Chat, Evaluation         kb + chat: api/kb.py (ReportKnowledgeBase)
  HTML, CSS, vanilla JS              page + report view: api/web.py
```

* **The UI only talks to the API**; it runs no agents and needs no keys. It is a static
  page (HTML, CSS and vanilla JavaScript, no framework or build step) that the API
  serves under `/app/` (`api/web.py`), so the whole application is one process on one
  origin: no CORS and no API URL setting. `GET /research/{id}/view` gives the page the
  verified report as paragraphs with numbered citations (numbered in Python, by the
  rule `render_markdown` uses, so the page and the Markdown download always agree). The
  page builds everything with DOM text nodes and is served with a Content-Security-Policy
  that allows only its own files, so report text and LLM output are never run as HTML.
  Research, Report, Analysis and Chat work today (start a topic, approve or edit the
  outline, read the cited report and request changes (T021), run the analysis through
  `POST /analysis/{id}` (T030), add the report to the knowledge base and chat with it
  (T037)); Evaluation explains the metrics and how to run them (results are CSV files).
* **Research runs** (`api/runs.py`): `POST /research` runs the planner and pauses for
  outline approval (202); `POST /research/{id}/outline` approves or edits it and
  resumes the run in the background; `GET /research/{id}` returns the status, outline
  and report; `POST /research/{id}/feedback` (T020) applies a change request to a
  completed run and returns the updated run, rolling back to the previous report if the
  update fails. `awaiting_approval`, `completed` and `failed` are derived from the
  checkpoint; `running` comes from an in-process set of executing threads, which also
  enforces the cap of 8 executing runs (429) and refuses a second decision or concurrent
  feedback (409). There
  is no per-run registry that could drift from the checkpoints.
* **Knowledge base** (`api/kb.py`): `POST /kb/{id}/ingest` ingests a completed run's
  verified report; `POST /chat/{id}` answers one chat turn.
* **One error format** for every non-2xx response (`api/errors.py`); provider failures
  map to 502/503 with fixed messages, and details go to the server log only.
