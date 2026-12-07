# ResearchPilot

A multi-agent research and insights platform. Give it a topic and it plans an outline, searches the web, reads the pages, and writes a cited research report. Every claim cites its sources, and claims the sources don't support are dropped. You approve the outline before the research starts, ask for changes to single sections afterwards, analyse the report, and chat with it. See [docs/Project_Brief.md](docs/Project_Brief.md) for the full brief and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the agent graphs, state design and key decisions.

What you can do:

- **Research:** start a run, approve or edit its outline, and get a cited report (search, read, write and verify, with one rewrite round for rejected claims).
- **Steer:** ask for changes to the finished report ("Make section 2 more detailed"); only the affected sections are researched again.
- **Chat:** put the report into a knowledge base and ask it questions. Answers cite the report's sections and sources, and say "I don't know" when the report doesn't cover the question.
- **Analyse:** sentiment per section and overall, sentiment per cited source (a local model), plus recommendations traceable to report sections.
- **Evaluate:** coverage, source diversity, structure, citation validity, groundedness, and per-run latency, tokens and cost; compare the system with and without its verification step.

## Quickstart

```bash
uv sync                          # install (Python 3.11+, https://docs.astral.sh/uv/)
cp .env.example .env             # then set GROQ_API_KEY (see "Which keys you need")
uv run pytest                    # optional: the tests run offline, without keys

uv run uvicorn api.main:app      # the API and the web UI on http://127.0.0.1:8000
```

Open http://127.0.0.1:8000, enter a topic on the **Research** page, approve the outline, and open the **Report** page when it's ready.

## Setup

Requires **Python 3.11+** and [uv](https://docs.astral.sh/uv/).

```bash
uv sync            # creates .venv and installs the exact versions in uv.lock
```

Without uv: `python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt`. With pip, use Python 3.11–3.14: Chroma depends on `onnxruntime`, which has no Python 3.15 build yet. uv skips it on 3.15 (the project never uses it), but pip can't.

Two local models are downloaded on first use and cached by Hugging Face under `~/.cache/huggingface`: the embeddings model (`BAAI/bge-small-en-v1.5`, about 130 MB) the first time you ingest a report into the knowledge base, and the per-source sentiment model (`cardiffnlp/twitter-roberta-base-sentiment-latest`, about 500 MB) the first time you run the analysis (skip it with `SOURCE_SENTIMENT_ENABLED=false`). Nothing else is downloaded: search and LLM providers are web APIs.

Runs, the cache, the knowledge base and chat history are stored under `data/` (git-ignored); see [Data and reset](#data-and-reset).

## Configuration

Copy `.env.example` to `.env` and fill it in. Settings are read by `core.config.get_settings()`; real environment variables take precedence over `.env`. Never commit `.env`.

### Which keys you need

| Feature | What it needs |
|---|---|
| Research, feedback, chat, analysis, eval judges | One LLM key: `GROQ_API_KEY` (default provider), or `GOOGLE_API_KEY` with `LLM_PROVIDER=gemini` |
| Web search | Nothing: DuckDuckGo works without a key. With `TAVILY_API_KEY`, Tavily is tried first |
| Knowledge-base embeddings | Nothing: a local model. Or `GOOGLE_API_KEY` with `EMBEDDINGS_PROVIDER=gemini` |
| Per-source sentiment | Nothing: a local model, run on the CPU |
| System metrics (latency, tokens, cost) and traces | `LANGSMITH_TRACING=true` and `LANGSMITH_API_KEY` |
| UI | Nothing: it is served by the API and only calls it |

Free tiers rate-limit often. The LLM SDKs and the search chain retry with backoff (`LLM_MAX_RETRIES`, `SEARCH_MAX_RETRIES`), and the disk cache keeps repeated searches and page reads off your quota.

### All settings

**LLM**

| Variable | Default | Description |
|---|---|---|
| `LLM_PROVIDER` | `groq` | Chat model provider: `groq` or `gemini` |
| `LLM_TEMPERATURE` | `0` | Sampling temperature (0–2) |
| `LLM_MAX_RETRIES` | `5` | Retries per LLM call on 429/5xx/timeouts, with exponential backoff (0–10) |
| `LLM_RPM` | `0` | Process-local requests-per-minute limit; `0` disables |
| `LLM_TPM` | `0` | Process-local prompt-plus-completion tokens-per-minute limit; `0` disables |
| `LLM_RPD` | `0` | Process-local requests-per-day limit; `0` disables |
| `LLM_TPD` | `0` | Process-local prompt-plus-completion tokens-per-day limit; `0` disables |
| `LLM_FALLBACK` | `false` | When the main LLM provider still fails after its retries, retry on the other one (Groq ↔ Gemini) if its API key is set; `true` turns it on |
| `GROQ_API_KEY` | – | Required when using Groq |
| `GROQ_MODEL` | `openai/gpt-oss-120b` | Groq model name (must support tool calling for structured output) |
| `GOOGLE_API_KEY` | – | Required when using Gemini (chat or embeddings) |
| `GEMINI_MODEL` | `gemini-2.5-flash` | Gemini model name |

**Web search**

| Variable | Default | Description |
|---|---|---|
| `SEARCH_PROVIDERS` | `tavily,ddgs` | Providers in fallback order: `tavily`, `ddgs` |
| `LOW_TRUST_DOMAINS` | `reddit.com,quora.com,...` (forums and social sites) | Sites a "replace the weak sources" change treats as weak and doesn't use as replacements (comma-separated; covers subdomains) |
| `SEARCH_TIMEOUT` | `10` | Max seconds per provider before falling back |
| `SEARCH_MAX_RETRIES` | `2` | Retries of a provider that answers 429, with backoff, before falling back (0–10) |
| `TAVILY_API_KEY` | – | Tavily key; Tavily is skipped when empty |
| `CACHE_ENABLED` | `true` | Cache search results and fetched pages on disk |
| `CACHE_DB` | `data/cache.sqlite` | SQLite file for the cache |
| `CACHE_TTL_HOURS` | `168` | Cached entries older than this are fetched again |

**Knowledge base and chat**

| Variable | Default | Description |
|---|---|---|
| `EMBEDDINGS_PROVIDER` | `huggingface` | `huggingface` (local sentence-transformers) or `gemini` |
| `HF_EMBEDDINGS_MODEL` | `BAAI/bge-small-en-v1.5` | Local embeddings model (downloaded on first use) |
| `GEMINI_EMBEDDINGS_MODEL` | `gemini-embedding-001` | Gemini embeddings model |
| `CHROMA_DIR` | `data/chroma` | Chroma directory, one collection per report |
| `RETRIEVER_K` | `4` | Most chunks retrieved per question (1–50) |
| `RETRIEVER_MIN_SCORE` | `0.5` | Lowest relevance score retrieved (cosine similarity, 0–1); tuned for bge-small |
| `CHAT_DB` | `data/chat.sqlite` | SQLite file with each chat session's history |
| `CHAT_HISTORY_TURNS` | `4` | Earlier turns used to rewrite a follow-up into a standalone question (0–20) |

**Analysis**

| Variable | Default | Description |
|---|---|---|
| `HF_SENTIMENT_MODEL` | `cardiffnlp/twitter-roberta-base-sentiment-latest` | Local per-source sentiment model (downloaded on first use; negative/neutral/positive labels) |
| `SOURCE_SENTIMENT_ENABLED` | `true` | `false` skips per-source sentiment in the analysis graph (no model download) |

**Runs, tracing and UI**

| Variable | Default | Description |
|---|---|---|
| `CHECKPOINT_DB` | `data/checkpoints.sqlite` | SQLite file holding every research run (pause, resume, feedback) |
| `LANGSMITH_TRACING` | `false` | Send traces to LangSmith |
| `LANGSMITH_API_KEY` | – | Required when tracing is on |
| `LANGSMITH_PROJECT` | `research-pilot` | LangSmith project name |
| `APP_VERSION` | `v1` | Version tag on every traced run (to compare system versions) |

Relative paths are resolved against the project root.

## Run the backend (API)

```bash
uv run uvicorn api.main:app --reload    # http://127.0.0.1:8000, interactive docs at /docs
```

Run it with a **single worker** and keep it on **localhost**. There is no authentication yet: anyone who can reach the port can start runs (each one spends LLM and search quota) and read any run, so keep uvicorn's default `127.0.0.1` bind. Runs live in the checkpoint file (`CHECKPOINT_DB`), so a run waiting for outline approval survives a restart; a run that was executing when the server stopped shows as `failed`.

### A research run, step by step

**1. Start a run.** The request waits while the planner builds the outline, then the run pauses for your approval:

```bash
curl -i -X POST http://127.0.0.1:8000/research \
  -H "Content-Type: application/json" \
  -d '{"topic": "electric two-wheelers India policy"}'
# 202 Accepted, location: /research/<thread_id>
# {"thread_id": "<thread_id>", "status": "awaiting_approval", "outline": {...}}
```

**2. Approve or edit the outline.** The run then continues in the background: search, read, write and verify, with one rewrite round for claims verify rejects.

```bash
curl -i -X POST http://127.0.0.1:8000/research/<thread_id>/outline \
  -H "Content-Type: application/json" -d '{"decision": "approve"}'
# or replace the outline (sections can be added, removed, renamed or reordered):
#   -d '{"decision": "edit", "sections": [{"title": "Market"}, {"title": "Policy", "subtopics": ["FAME-II"]}]}'
# 202 Accepted: {"thread_id": "<thread_id>", "status": "running"}
```

**3. Poll the run** until `status` is `completed` or `failed`:

```bash
curl http://127.0.0.1:8000/research/<thread_id>
# {"thread_id": "...", "status": "completed", "topic": "...", "outline": {...},
#  "report": {...}, "version": 1, "errors": [], "error": null}
```

| Status | Meaning |
|---|---|
| `awaiting_approval` | The outline is ready and waits for step 2; nothing runs until then |
| `running` | Search, reading, writing and verification are in progress |
| `completed` | The run finished; `report` holds the report |
| `failed` | The run raised an error (`error.code` `RUN_FAILED`) or stopped when the server did (`RUN_STOPPED`); details are in the server log |

The report is checked for citation integrity before it is returned: if a claim cites a source the report doesn't hold, `report` is `null` and `error.code` is `INTEGRITY_FAILED`. `errors` lists recoverable problems during the run (unreadable pages, dropped claims).

**4. Ask for changes** once the run is `completed`. Only the affected sections are researched again, and the call returns when they are done:

```bash
curl -X POST http://127.0.0.1:8000/research/<thread_id>/feedback \
  -H "Content-Type: application/json" -d '{"instruction": "Make section 2 more detailed"}'
# 200 {"thread_id", "change": {...}, "run": {...}}
```

- `change` says how the request was handled: `change_type` (`add_subtopic`, `expand_section`, `replace_sources` or `unsupported`), the target `section_ids`, `status` (`applied`, `partial`, `failed` or `unsupported`) and which sections were `updated` or `kept`. `run` is the updated run, with `version` up by one when a section changed.
- Add `"section_id"` to fix the target section; otherwise it is found from the instruction ("section 3").
- If the update fails (e.g. a provider error), the run goes back to its previous report, still `completed`, and you can send the same request again.

**5. Chat with the report:** see [Knowledge base and chatbot](#knowledge-base-and-chatbot).

At most 8 runs execute at once (`MAX_ACTIVE_RUNS` in `api/runs.py`); runs waiting for approval don't count. Beyond that, starting, approving or giving feedback returns `429`.

### Without the API

Run the research agent straight from Python (no pause for approval):

```python
from agents.research.graph import run_research
from agents.research.compile import compile_report, report_markdown

state = run_research("State of electric two-wheelers in India")
report = compile_report(state)          # verified sections only, cited sources only
print(report_markdown(state))           # Markdown with numbered citations and references
```

## Run the UI

The UI is a web page built with HTML, CSS and vanilla JavaScript (`ui/`: no framework, no build step). The API serves it, so there is one thing to start:

```bash
uv run uvicorn api.main:app        # then open http://127.0.0.1:8000
```

`http://127.0.0.1:8000/` redirects to the page at `/app/`. The page needs no LLM or search keys and no settings of its own: it calls the API on the same address. uvicorn's default `127.0.0.1` bind keeps it on **localhost only** (see [Run the backend](#run-the-backend-api)). Reports show only sections that passed verification. The page remembers the current run, the last change request and the chat per browser tab, so a reload keeps them.

| Page | What it does |
|---|---|
| Research | Enter a topic, review the planned outline and approve it, or edit it first (rename, reorder, remove or add sections and subtopics), then follow progress (steps, a progress bar and each section's status) until the report is ready |
| Report | The report with clickable citations (each number opens its source), a contents list and a Markdown download; paste a run ID to open an earlier run. Once it is ready, **Request a change** ("Make section 2 more detailed", "Replace the weak sources in section 3"): only the affected sections are redone, the result is shown and the updated sections are marked "updated" |
| Analysis | Run the analysis of a finished report (or re-show the stored one): overall and per-section sentiment badges with justifications and a distribution bar, recommendation cards (takeaways, opportunities, risks, next steps) naming their sections, and per-source sentiment with score bars; warns when the report changed since |
| Chat | Add a finished report to the knowledge base, then ask about it: the conversation is kept (follow-ups like "and in 2024?" work), every answer's citations are shown as chips (the report section, plus its sources as links), "I don't know" answers say why, and "New conversation" starts over |
| Evaluation | What the evaluation measures and how to run it (results are CSV files, see [Evaluation](#evaluation)) |

Two read-only routes exist for the page (`api/web.py`): `GET /research/{id}/view` returns the verified report as paragraphs with numbered citations and the reference list, and `GET /research/{id}/report.md` is the Markdown download. The page builds everything with DOM text nodes and is served with a Content-Security-Policy that allows only its own files, so report text, page titles and LLM output are never run as HTML or script.

## Knowledge base and chatbot

Once a run is `completed`, put its report into the knowledge base, then ask questions:

```bash
curl -X POST http://127.0.0.1:8000/kb/<thread_id>/ingest
# 200 {"report_id": "<thread_id>", "sections": 4, "chunks": 9, "embeddings": "huggingface:BAAI/bge-small-en-v1.5"}

curl -X POST http://127.0.0.1:8000/chat/<thread_id> -H "Content-Type: application/json" \
  -d '{"question": "How fast are EV sales growing?"}'
# 200 {"session_id": "...", "status": "answered", "answer": "EV sales grew 40% in 2025 [1].",
#      "citations": [{"number": 1, "section_title": "Market", "source_urls": ["https://..."], ...}], ...}

curl -X POST http://127.0.0.1:8000/chat/<thread_id> -H "Content-Type: application/json" \
  -d '{"question": "And in 2024?", "session_id": "<session_id>"}'   # a follow-up in the same conversation
```

- **Ingest** works once the run is `completed` and stores only its verified sections, one Chroma collection per report. Call it again (e.g. after feedback) to replace the earlier version.
- **Answers** come only from the retrieved parts of the report. Each citation number names the report section and its sources. `answer` is plain text: escape it when rendering.
- **"I don't know"** (`status: "not_found"`, with a `reason`) comes back when nothing in the report is relevant enough (`RETRIEVER_MIN_SCORE`), or the model can't answer from what was retrieved.
- **Follow-ups** are rewritten into standalone questions from the last `CHAT_HISTORY_TURNS` turns (`standalone_question` shows what was searched). Omit `session_id` to start a conversation and send the returned one with follow-ups. A session stays with the report it started on.

The same from Python:

```python
from kb.store import ingest_report
from kb.chat import chat
from kb.sessions import ChatSessions

ingest_report(report, thread_id)                  # chunk, embed, store; run again to replace
sessions = ChatSessions.from_settings()
reply = chat(thread_id, "How fast are EV sales growing?", sessions=sessions)
reply = chat(thread_id, "And in 2024?", sessions=sessions, session_id=reply.session_id)
reply.answer.text, reply.answer.citations
```

How it works:

- **Chunks** (`kb/chunker.py`) never cross a section. Claims are packed whole up to about 1,200 characters, and each chunk keeps its section and the URLs of the sources its claims cite.
- **Embeddings** (`kb/embeddings.py`) are swappable through `EMBEDDINGS_PROVIDER`. Each collection records the model that built it; asking with another model gives `REINGEST_REQUIRED` until you ingest again.
- **Retrieval** (`kb/retriever.py`) returns at most `RETRIEVER_K` chunks with a cosine score of at least `RETRIEVER_MIN_SCORE`. The default 0.5 fits bge-small (off-topic questions score about 0.25–0.45, matching chunks 0.65–0.8); another model needs its own threshold.
- **Answers** (`kb/answer.py`) cite retrieved passages only; a paragraph without a citation is dropped, and citations are built from the chunks, never from the model's text.
- **Memory** (`kb/chat.py`, `kb/sessions.py`) keeps each session's turns in `CHAT_DB`.

## Analysis

Sentiment per section and overall, sentiment per cited source, and recommendations (takeaways, opportunities, risks, next steps) that each cite the report sections they rest on. It runs as its own LangGraph graph on a finished report:

```python
from agents.analysis.graph import run_analysis
from agents.research.compile import compile_report

result = run_analysis(compile_report(state))        # traced as module "analysis"
result["section_sentiments"], result["overall_sentiment"], result["recommendations"]
result["source_sentiments"]                          # by source ID
```

- **Section and overall sentiment** and **recommendations** use your LLM key. Every recommendation names the report sections it comes from.
- **Per-source sentiment** (`agents/analysis/source_sentiment.py`) needs no key: it classifies the page text of every cited source with a local Hugging Face model (`HF_SENTIMENT_MODEL`) and aggregates the passages per source into `result["source_sentiments"][source_id]` (label, mean negative/neutral/positive scores, passage counts). The first run downloads the model (about 500 MB, cached by Hugging Face afterwards), and it runs on the CPU inside the analysis run. Set `SOURCE_SENTIMENT_ENABLED=false` to skip it.
- **Limitation:** the default sentiment model was trained on tweets; on factual article text it leans towards `neutral`, so "neutral" often means "factual". Look at the mean `scores` for how close the other labels came.

Through the API (or the UI's Analysis page), for a `completed` run:

```bash
curl -X POST http://127.0.0.1:8000/analysis/<thread_id>   # 200, waits until done (several LLM calls + local model)
curl http://127.0.0.1:8000/analysis/<thread_id>           # 200, the stored analysis; 404 NOT_ANALYSED before the first run
```

- The response holds the analysed `report` (verified sections only), `section_sentiments` (report order), `overall_sentiment`, `source_sentiments` (cited sources, reference order), `recommendations` (each item names its report sections) and `errors`. Justifications and recommendation texts are plain text; escape them when rendering.
- The analysis is stored (same SQLite file as the runs, separate threads `analysis:<thread_id>`), so `GET` re-reads it without LLM calls, also while a new analysis of the run is running. `stale` is `true` when the report has changed since (e.g. after feedback); `POST` again to redo it. A failed analysis keeps the previous one.
- Like ingest, it needs a `completed` run with verified sections (else `409`); a second analysis of the same run while one is running is `409`, more than 4 analyses at once `429` (`MAX_ACTIVE_ANALYSES`).

## Evaluation

`eval/test_set.json` holds the test topics. Each has the aspects a good report should cover (`expected_aspects`) and chat questions (`chat_qa`: `answerable` ones, and `unanswerable` ones the chatbot should say "I don't know" to).

**Report metrics** for one finished report:

```python
import json
from agents.research.graph import run_research
from agents.research.compile import compile_report
from eval.report_metrics import report_metrics
from eval.citation_metrics import citation_metrics

case = json.load(open("eval/test_set.json"))["topics"][0]
state = run_research(case["topic"], thread_id=f"eval-{case['id']}")
report = compile_report(state)

quality = report_metrics(report, case["expected_aspects"])
quality.coverage.score, quality.diversity.score, quality.structure.overall

citations = citation_metrics(report)
citations.citation_validity.score, citations.groundedness.score, citations.groundedness.hallucination_rate
```

| Metric | Module | How |
|---|---|---|
| Coverage | `eval/report_metrics.py` | LLM judge: share of expected aspects the report covers |
| Source diversity | `eval/report_metrics.py` | Computed: spread of cited domains (flags one site supplying over 40%) |
| Structure & readability | `eval/report_metrics.py` | LLM judge: clarity, organisation, flow (1–5) |
| Citation validity | `eval/citation_metrics.py` | Cited URLs exist and support the claim (HTTP check + LLM judge) |
| Groundedness | `eval/citation_metrics.py` | Share of claims backed by their cited passages; hallucination rate = 1 − score |

The judges use your LLM key (one call per report or per section), so they spend quota.

**System metrics** (latency, tokens, cost, LLM and tool calls) are read from LangSmith, so turn tracing on first (`LANGSMITH_TRACING=true`, `LANGSMITH_API_KEY`):

```python
from eval.system_metrics import record_thread_metrics

for m in record_thread_metrics(f"eval-{case['id']}"):   # also appended to eval/results/system_metrics.csv
    print(m.model_dump())
```

Every traced run is tagged with `APP_VERSION`, so you can compare two system versions in LangSmith (set a different `APP_VERSION` for each).

### Version comparison: with and without verify

Two versions of the system are defined in `eval/versions.py`: `with-verify` (the system as it ships) and `without-verify` (verify is replaced by a step that passes every drafted section unchanged, so no claim is checked or dropped and the rewrite loop never runs; everything else is the same). `run_version` runs a topic through one version and tags its LangSmith run with the version name, so the two versions' traces and system metrics stay apart:

```python
# continues the report-metrics example above (case, compile_report, the metric functions)
from eval.versions import run_version
from eval.compare import metric_row

state = run_version("without-verify", case["topic"], thread_id=f"eval-b-{case['id']}")
report = compile_report(state)
row = {"topic_id": case["id"], **metric_row(citation=citation_metrics(report),
                                            report=report_metrics(report, case["expected_aspects"]))}
```

The eval runner (below) writes these rows for every topic. Run it once per version, then compare the two files:

```bash
uv run python -m eval.compare eval/results/with-verify.csv eval/results/without-verify.csv \
  --labels "with verify" "without verify" --out eval/results/verify_comparison.md
```

The report has a table of every metric (mean per version over the topics both ran, the difference and the better version), Mermaid charts, a per-topic table and the findings: what verification changed in quality and what it cost. The findings are also printed.

### Eval runner: all topics, all metrics

One command runs every topic of `eval/test_set.json` through one version and writes every metric to a results CSV:

```bash
uv sync --group eval                                   # once: RAGAS, for the chatbot metrics
uv run python -m eval.run                              # version with-verify -> eval/results/with-verify.csv
uv run python -m eval.run --version without-verify     # -> eval/results/without-verify.csv
```

For each topic it runs the research graph (no outline approval), computes citation validity, groundedness, coverage, source diversity and structure, adds the report to the knowledge base and asks its chat questions (RAGAS scores and "I don't know" accuracy), then reads latency, tokens and cost from LangSmith. The system columns stay blank unless tracing is on (`LANGSMITH_TRACING=true`, `LANGSMITH_API_KEY`); if LangSmith keeps failing or still shows the run unfinished after a few polls (its numbers would be partial), they stay blank, `system_error` says why, and the topic's other metrics still count.

- **Checked before the first topic**, so a setup problem spends no quota: the results file (same columns, UTF-8), RAGAS, and the LLM and embeddings (a missing key for either stops the run here).
- One row per topic, appended as soon as the topic is done, so an interrupted run keeps the finished topics. `--out` writes elsewhere, `--test-set` reads another test set.
- A topic that fails gets `status=error`, its error and the metrics computed before it failed; the other topics still run and the exit code is 1. Rerun the command to retry: it appends again, and `eval.compare` uses each topic's last row **with `status=ok`**, so failed rows never replace a good result. A key or RAGAS error that only shows up during a topic writes that topic's row, then stops the run.
- **The disk cache is off during the run** (whatever `CACHE_ENABLED` says), so the version run second doesn't reuse the first one's searches and page reads, which would make its latency look better. `--use-cache` keeps it on for cheaper trial runs; the `cache` column records which.
- Columns: `topic_id`, `topic`, `version`, `thread_id`, `status`, `error`, `cache`, `sections`, `sources`; the report-quality and system metrics under the names `eval.compare` reads; the chatbot metrics `faithfulness`, `answer_relevancy`, `context_precision`, `context_recall`, `correct_refusal_rate`, `false_refusal_rate`, `chat_errors` (compare them with `--extra-metrics`); and `system_error`.
- It spends LLM quota: a full research run plus the judge calls for every topic. Each run's reports are added to the knowledge base (`CHROMA_DIR`) under their `thread_id`.

## API errors

Every error response has the same body; `fields` appears only on `422`:

```json
{"error": {"code": "VALIDATION_ERROR",
           "message": "The request is invalid; see fields.",
           "fields": [{"loc": ["body", "topic"], "message": "String should have at least 1 character"}]}}
```

| Status | `code` | When |
|---|---|---|
| `404` | `NOT_FOUND` | Unknown `thread_id` or route |
| `404` | `NOT_ANALYSED` | `GET /analysis/{thread_id}` before the run was analysed (`POST /analysis/{thread_id}` first) |
| `405` | `METHOD_NOT_ALLOWED` | Wrong HTTP method; see the `Allow` header |
| `409` | `RUN_CONFLICT` | Outline decision for a run that isn't waiting for one; feedback, ingest or analysis for a run that isn't completed (or ingest/analysis with no verified section); analysing a run that is already being analysed |
| `409` | `NOT_INGESTED` | Chat before the report was ingested |
| `409` | `REINGEST_REQUIRED` | The report was ingested with another embeddings model; ingest it again |
| `409` | `SESSION_CONFLICT` | The chat `session_id` belongs to another report; omit it to start a new session |
| `422` | `VALIDATION_ERROR` | Invalid body or path; `fields` gives each location and reason, without the submitted value |
| `429` | `TOO_MANY_RUNS` | 8 runs (or 4 analyses) are already executing; try again later |
| `500` | `INTERNAL_ERROR` | A bug; the traceback is in the server log |
| `502` | `PLANNER_ERROR` | The planner returned an unusable outline after its retries |
| `502` | `ANSWER_ERROR` | The chat LLM didn't return a usable answer |
| `502` | `PROVIDER_ERROR` | The LLM or embeddings provider failed (network, 5xx...) |
| `503` | `PROVIDER_RATE_LIMITED` | The provider still answered `429` after backoff; wait for `Retry-After` |
| `503` | `PROVIDER_AUTH_FAILED` | The provider refused the key or account (`401`/`403`); retrying won't help until it's fixed |
| `503` | `CONFIG_ERROR` | A required API key is missing; the message names the variable |
| other | `HTTP_ERROR` | Any other HTTP error from the framework (none expected today) |

Branch on `code` (and `Retry-After`), not on `message`. Messages are fixed text, so provider responses, URLs and LLM output never reach the client; details are in the server log. `502`/`503` provider errors come from requests that call a provider directly: starting a run (the planner), feedback, ingest, chat and analysis. A provider failure later in a run (it runs in the background) ends the run as `failed` with `RUN_FAILED`.

## Development

### Tests

```bash
uv run pytest                          # everything but the browser tests; offline, no keys needed
uv run pytest tests/test_search.py     # one file
uv run pytest -k tavily                # by keyword
```

Tests never touch the network or real keys: providers are replaced with fakes. The one test that runs the real embeddings model runs only when bge-small is already in your Hugging Face cache, and then offline. The smoke tests (`tests/test_smoke_research.py`) run the whole research graph with every real node and fake only the LLM and the web.

**End-to-end tests** (`tests/e2e/`) drive the real web UI in Chromium (Playwright) against the real API server, which also serves the page. Only the agent nodes and the LLMs are stubs (`tests/e2e/stub_app.py`), so the tests are deterministic, need no keys and make no LLM, search or tracing calls. They cover the outline review, editing and approval, progress, the report with linked citations, the Markdown download, change requests, the analysis page, chat with citations, opening a run by ID, the phone layout, user/model text shown as text (never as HTML), and every error state (provider error while planning, failed run, run with no verified section, unknown run ID, unreachable server).

```bash
uv run playwright install chromium     # once
uv run pytest -m e2e                   # starts the server on a free port, ~25 s
uv run pytest -m e2e --headed          # watch the browser
```

Plain `uv run pytest` skips them (`-m "not e2e"` in `pyproject.toml`).

### LLM and search

Get chat models from the factory, so the provider is a config change:

```python
from core.llm import get_llm

llm = get_llm()                      # provider and model from .env
llm = get_llm("gemini")              # or a provider explicitly
```

Search with `tools.search.search(query, k)`; it hides which provider answered. Providers are tried in `SEARCH_PROVIDERS` order: if Tavily fails or finds nothing, DuckDuckGo is used. A provider that answers `429` is retried first (`SEARCH_MAX_RETRIES`, waits of about 1 s, 2 s, 4 s..., at most 8 s); a provider asking for a longer wait is skipped at once. `SearchError` is raised only if every provider fails.

### Data and reset

| Path | Holds | Reset |
|---|---|---|
| `data/checkpoints.sqlite` | Every research run | Delete the file (all runs are lost) |
| `data/cache.sqlite` | Cached searches and page text | `uv run python -m tools.cache clear` (or `--namespace search` / `page`) |
| `data/chroma/` | The knowledge base, one collection per report | Delete the folder, then ingest again |
| `data/chat.sqlite` | Chat sessions and their turns | Delete the file |
| `eval/results/` | Saved system metrics, version results and comparison reports | Delete the files |

`uv run python -m tools.cache stats` shows what the cache holds; `prune` removes expired entries.

### Troubleshooting

| Symptom | What to do |
|---|---|
| `503 CONFIG_ERROR`, or `ConfigError` in Python | The message names the missing key: add it to `.env` |
| `503 PROVIDER_RATE_LIMITED` | A free-tier limit; wait for `Retry-After`. Re-runs of the same topic hit the cache |
| `503 PROVIDER_AUTH_FAILED` | Check the key, and that the account can use the model |
| `409 NOT_INGESTED` | Call `POST /kb/<thread_id>/ingest` first |
| `409 REINGEST_REQUIRED` | You changed the embeddings model: ingest the report again |
| Chat always says "I don't know" | Nothing scored above `RETRIEVER_MIN_SCORE`; ask about what the report covers, or lower it a little for another embeddings model |
| UI shows "Cannot reach the ResearchPilot server" | The server stopped: start it again with `uv run uvicorn api.main:app` |
| `pip install` fails on `onnxruntime` | Use Python 3.11–3.14 with pip, or use uv |
| `uv run pytest -m e2e` can't find a browser | Run `uv run playwright install chromium` once |

### Project layout

| Folder | Purpose |
|---|---|
| `core/` | Shared building blocks: config, data models, LLM factory, rate-limit backoff, citations, Markdown rendering, LangSmith tagging |
| `agents/research/` | The research graph: planner, outline approval, search, reader, writer, verify, rewrite loop, feedback |
| `agents/analysis/` | The analysis graph: section, overall and per-source sentiment, and recommendations |
| `tools/` | Web search (with fallback and cache) and page fetching |
| `kb/` | Knowledge base: chunking, embeddings, Chroma store, retriever, grounded answers, chat memory |
| `api/` | FastAPI backend |
| `ui/` | Web UI: HTML, CSS and vanilla JavaScript (no build step), served by the API under `/app/` |
| `eval/` | Test set, metrics, and the version comparison |
| `prompts/` | LLM prompts |
| `tests/` | Offline tests, plus browser end-to-end tests in `tests/e2e/` |
| `docs/` | The brief, the [architecture](docs/ARCHITECTURE.md) and a plan per ticket (`docs/plan/`) |

### Contributing

- `main` is protected: work on a branch and open a pull request using `.github/pull_request_template.md`.
- Add dependencies with `uv add <package>` (or `uv add --dev <package>`), then mirror them in `requirements.txt`.
- Every new setting goes into `core/config.py`, `.env.example` and the settings tables above.
- Never commit secrets. `.env` is git-ignored.
