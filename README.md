# ResearchPilot

A multi-agent research and insights platform: give it a topic and it plans, searches, reads and writes a cited research report, then lets you steer it, analyse it and chat with it. See [docs/Project_Brief.md](docs/Project_Brief.md) for the full brief and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the agent graphs, state design and key decisions.

## Project layout

| Folder    | Purpose                                                               |
|-----------|-----------------------------------------------------------------------|
| `core/`   | Shared building blocks: config loader, data models, LLM factory, rate-limit backoff, LangSmith run tagging |
| `agents/` | LangGraph agents (research/report agent, analysis agent)              |
| `tools/`  | Agent tools: web search, page fetching, content extraction            |
| `kb/`     | Knowledge base: chunking, embeddings, vector store, RAG chatbot       |
| `api/`    | FastAPI backend: start a research run, poll its status and report     |
| `ui/`     | Streamlit UI: research, report, analysis, chat and evaluation pages   |
| `eval/`   | Evaluation: test topics, metrics, version comparison                  |
| `tests/`  | Unit tests                                                            |
| `docs/`   | Project documentation: [architecture](docs/ARCHITECTURE.md), per-ticket plans in `docs/plan/` |

## Setup

Requires Python 3.11+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync            # create .venv and install dependencies from uv.lock
uv run pytest      # run the tests
```

Without uv: `python -m venv .venv && source .venv/bin/activate && pip install -r requirements.txt`.

## Environment variables

Copy `.env.example` to `.env` and fill in your keys. Settings are loaded by `core.config.get_settings()`; real environment variables take precedence over `.env`.

| Variable            | Default                   | Description                                  |
|---------------------|---------------------------|----------------------------------------------|
| `LLM_PROVIDER`      | `groq`                    | Default chat model provider: `groq` or `gemini` |
| `LLM_TEMPERATURE`   | `0`                       | Sampling temperature (0–2)                   |
| `LLM_MAX_RETRIES`   | `5`                       | Retries per LLM call on 429/5xx/timeouts, with exponential backoff (0–10) |
| `GROQ_API_KEY`      | –                         | Required when using Groq                     |
| `GROQ_MODEL`        | `openai/gpt-oss-120b`     | Groq model name (must support tool calling for structured output) |
| `GOOGLE_API_KEY`    | –                         | Required when using Gemini                   |
| `GEMINI_MODEL`      | `gemini-2.5-flash`        | Gemini model name                            |
| `EMBEDDINGS_PROVIDER` | `huggingface`           | Knowledge-base embeddings: `huggingface` (local sentence-transformers) or `gemini` |
| `HF_EMBEDDINGS_MODEL` | `BAAI/bge-small-en-v1.5` | Local embeddings model (downloaded on first use) |
| `GEMINI_EMBEDDINGS_MODEL` | `gemini-embedding-001` | Gemini embeddings model (needs `GOOGLE_API_KEY`) |
| `HF_SENTIMENT_MODEL` | `cardiffnlp/twitter-roberta-base-sentiment-latest` | Local per-source sentiment model (downloaded on first use; negative/neutral/positive labels) |
| `SOURCE_SENTIMENT_ENABLED` | `true`              | `false` skips per-source sentiment in the analysis graph (no model download) |
| `CHROMA_DIR`        | `data/chroma`             | Chroma directory for the knowledge base, one collection per report (relative to project root) |
| `RETRIEVER_K`       | `4`                       | Most chunks the retriever returns per question (1–50) |
| `RETRIEVER_MIN_SCORE` | `0.5`                   | Lowest relevance score returned (cosine similarity, 0–1); tuned for bge-small |
| `CHAT_DB`           | `data/chat.sqlite`        | SQLite file with each chat session's history (relative to project root) |
| `CHAT_HISTORY_TURNS`| `4`                       | Earlier turns used to rewrite a follow-up into a standalone question (0–20) |
| `SEARCH_PROVIDERS`  | `tavily,ddgs`             | Search providers in fallback order: `tavily`, `ddgs` |
| `LOW_TRUST_DOMAINS` | `reddit.com,quora.com,...` (forums and social sites) | Sites a "replace the weak sources" change treats as weak and doesn't use as replacements (comma-separated; covers subdomains) |
| `SEARCH_TIMEOUT`    | `10`                      | Max seconds per provider before falling back |
| `SEARCH_MAX_RETRIES`| `2`                       | Retries of a provider that answers 429, with exponential backoff, before falling back (0–10) |
| `TAVILY_API_KEY`    | –                         | Tavily key; Tavily is skipped when empty     |
| `CHECKPOINT_DB`     | `data/checkpoints.sqlite` | SQLite file for paused/resumable runs (relative to project root) |
| `CACHE_ENABLED`     | `true`                    | Cache search results and fetched pages on disk |
| `CACHE_DB`          | `data/cache.sqlite`       | SQLite file for the cache (relative to project root) |
| `CACHE_TTL_HOURS`   | `168`                     | Cached entries older than this are fetched again |
| `LANGSMITH_TRACING` | `false`                   | Enable LangSmith tracing                     |
| `LANGSMITH_API_KEY` | –                         | Required when tracing is enabled             |
| `LANGSMITH_PROJECT` | `research-pilot`          | LangSmith project name                       |
| `APP_VERSION`       | `v1`                      | Version tag added to every traced run        |
| `API_URL`           | `http://127.0.0.1:8000`   | Base URL of the API that the Streamlit UI calls |

## Using the LLM

Always get chat models from the factory so the provider can be swapped through config:

```python
from core.llm import get_llm

llm = get_llm()                      # provider/model from .env
llm = get_llm("gemini")              # or pick a provider explicitly
```

Rate limits: Groq and Gemini both retry `429`, `5xx` and timeouts with exponential backoff and honour the provider's `Retry-After`. `get_llm()` sets how many retries from `LLM_MAX_RETRIES` (default 5; pass `max_retries=` to override one model).

## Web search

Use `tools.search.search()`; it hides which provider answered:

```python
from tools.search import search

results = search("electric two-wheelers India policy", k=5)
for r in results:
    print(r.title, r.url, r.snippet, r.provider)   # provider: "tavily" or "ddgs"
sources = [r.to_source() for r in results]        # -> core.models.Source
```

Providers are tried in `SEARCH_PROVIDERS` order. If Tavily fails (rate limit, quota, bad key, network error, timeout) or returns nothing, DuckDuckGo (`ddgs`) is used automatically (a failure is logged as a warning, an empty result at info level). Each provider gets at most `SEARCH_TIMEOUT` seconds. `SearchError` is raised only if every provider fails. With no `TAVILY_API_KEY`, search runs on DuckDuckGo alone.

A provider that answers `429` is retried first: up to `SEARCH_MAX_RETRIES` times (default 2), waiting about 1 s, then 2 s, 4 s... (at most 8 s, with jitter) before falling back. A provider that asks for a longer wait (`Retry-After` over 8 s) is not retried: the chain falls back at once. Other failures fall back at once. The backoff helpers live in `core/retry.py`.

### Disk cache

Search results and fetched page text are cached in `data/cache.sqlite` (`CACHE_DB`), so re-running a topic during development or evaluation spends no search quota and downloads nothing again until entries are older than `CACHE_TTL_HOURS` (7 days). Only full answers from the first search provider and readable pages are cached; short, empty, failed and fallback answers are retried. References show when each page was actually downloaded. Turn it off with `CACHE_ENABLED=false`, or manage it from the command line:

```bash
uv run python -m tools.cache stats                       # entries per namespace
uv run python -m tools.cache clear                       # empty it (or --namespace search|page)
uv run python -m tools.cache prune                       # delete expired entries
```

Clear the `search` namespace when you want fresh results for a query before the TTL runs out.

## Knowledge base: chunks and embeddings

A finished report is split into chunks that keep where their text came from, then embedded:

```python
from kb.chunker import chunk_report
from kb.embeddings import get_embeddings

chunks = chunk_report(report)                  # never crosses a section; ~1200 chars each
chunks[0].section_id, chunks[0].section_title  # "market-size", "Market size"
chunks[0].source_ids, chunks[0].source_urls    # only the sources this chunk's claims cite
documents = [c.to_document() for c in chunks]  # LangChain Documents, flat metadata

embeddings = get_embeddings()                  # bge-small by default (LangChain `Embeddings`)
vectors = embeddings.embed_documents([d.page_content for d in documents])
```

- Chunk ids are `<section_id>#<n>`, so after a section is edited only its chunks change (`chunk_section(section, report.sources)`).
- Claims stay whole where possible; a claim longer than a chunk is split at sentence ends, and every piece keeps its sources and inline `[S1]` markers.
- The embeddings provider is swappable through config: `EMBEDDINGS_PROVIDER=huggingface` (local `BAAI/bge-small-en-v1.5`, no key, downloaded once, about 130 MB) or `gemini` (uses `GOOGLE_API_KEY`). Changing the model changes the vector space, so build the knowledge base again after switching.

### Vector store and retriever

Ingest a report into Chroma (one collection per report, in `CHROMA_DIR`), then search it:

```python
from kb.store import ingest_report, delete_report
from kb.retriever import ReportRetriever, retrieve

ingest_report(report, report_id=thread_id)   # chunk + embed + store; run again to replace it
hits = retrieve(thread_id, "How fast are EV sales growing?")   # k / min score from config
for chunk, score in hits:                    # most relevant first, score in [0, 1]
    print(score, chunk.section_title, chunk.source_urls)
retrieve(thread_id, "Who won the world cup?")   # [] -> "not in the knowledge base"

retriever = ReportRetriever(report_id=thread_id, k=6, min_score=0.4)  # LangChain retriever
docs = retriever.invoke("What subsidies exist?")   # Documents; metadata has "score"
delete_report(thread_id)
```

- Ingesting the same `report_id` again replaces the whole collection: chunks of removed or edited sections are gone. Everything is embedded before Chroma is touched and the new version is built in a staging collection, so a failed ingest leaves the old version in place.
- The score is the cosine similarity of question and chunk, clipped to 0–1 (`1 - cosine distance`). Only chunks with `score >= RETRIEVER_MIN_SCORE` come back, at most `RETRIEVER_K` of them. The default 0.5 fits bge-small (off-topic questions score about 0.25–0.45, matching chunks 0.65–0.8); another model needs its own threshold.
- Each collection records the embeddings model it was built with. Searching it with another model raises `EmbeddingsMismatchError`; ingest the report again to rebuild it with the new model.
- Chroma's anonymized telemetry is switched off.

### Grounded answers

Answer a question from the report only, with citations, or say "I don't know":

```python
from kb.answer import answer_question

answer = answer_question(thread_id, "How fast are EV sales growing?")
answer.status      # "answered" or "not_found"
answer.text        # "EV sales grew 40% in 2025 [1]."  (plain text: escape it when rendering)
for c in answer.citations:   # what each number points to
    print(c.number, c.section_title, c.source_urls)
```

- The LLM sees only the retrieved chunks (`RETRIEVER_K`, `RETRIEVER_MIN_SCORE`) and must cite them; a paragraph without a citation is dropped. Each citation number names the report section and the sources behind it, taken from the retrieved chunks, never from the model's text.
- "I don't know: the report doesn't cover that." comes back (`status="not_found"`, with a `reason`) when no chunk clears the threshold (the LLM isn't called), when the model says the passages don't answer the question, or when none of its paragraphs cites a passage.
- `answer.contexts` lists the retrieved chunks and their scores, for evaluation.

### Chat with follow-up questions

`chat()` adds conversation memory: each session belongs to one report and keeps its turns in `CHAT_DB`.

```python
from kb.chat import chat
from kb.sessions import ChatSessions

sessions = ChatSessions.from_settings()
reply = chat(thread_id, "How fast are EV sales growing?", sessions=sessions)   # new session
reply = chat(thread_id, "And in 2024?", sessions=sessions, session_id=reply.session_id)
reply.standalone_question   # "How fast were EV sales growing in 2024?"
reply.answer                # grounded answer with citations, or "I don't know"
```

- A follow-up is rewritten into a standalone question from the last `CHAT_HISTORY_TURNS` turns before it is searched and answered; the first question of a session is used as is. If the rewrite fails, the original question is used.
- A session is bound to the report of its first turn; using it with another report raises `SessionConflictError`. A turn is stored only after an answer was produced.

## Analysis: per-source sentiment

`run_analysis(report)` (`agents/analysis/graph.py`) also classifies the text of every cited source with a local Hugging Face model (`HF_SENTIMENT_MODEL`, default `cardiffnlp/twitter-roberta-base-sentiment-latest`) and aggregates the passages per source into `result["source_sentiments"][source_id]` (label, mean negative/neutral/positive scores, passage counts).

- **First run downloads the model** (about 500 MB, cached by Hugging Face afterwards), and it runs on the CPU inside the analysis run. Set `SOURCE_SENTIMENT_ENABLED=false` to skip it.
- **Limitation:** the default model was trained on tweets; on factual article text it leans towards `neutral`, so "neutral" often means "factual". Look at the mean `scores` for how close the other labels came.

## Run the API

```bash
uv run uvicorn api.main:app --reload    # serves on http://127.0.0.1:8000
```

Run it with a **single worker** and keep it on **localhost**. Runs are stored in the SQLite checkpoint file (`CHECKPOINT_DB`, default `data/checkpoints.sqlite`), so a run waiting for outline approval survives a restart; a run that was executing when the server stopped shows as `failed`. There is no authentication yet: anyone who can reach the port can start runs (each one spends LLM and search quota) and read any run, so keep uvicorn's default `127.0.0.1` bind and do not expose it publicly.

**1. Start a run.** The request waits while the planner builds the outline, then the run pauses for your approval (T017):

```bash
curl -i -X POST http://127.0.0.1:8000/research \
  -H "Content-Type: application/json" \
  -d '{"topic": "electric two-wheelers India policy"}'
# 202 Accepted
# location: /research/<thread_id>
# {"thread_id": "<thread_id>", "status": "awaiting_approval", "outline": {...}}
```

**2. Approve or edit the outline.** The run then continues in the background (search → read → write → verify, with one rewrite round for claims verify rejects):

```bash
curl -i -X POST http://127.0.0.1:8000/research/<thread_id>/outline \
  -H "Content-Type: application/json" -d '{"decision": "approve"}'
# or replace the outline (sections can be added, removed, renamed or reordered):
#   -d '{"decision": "edit", "sections": [{"title": "Market"}, {"title": "Policy", "subtopics": ["FAME-II"]}]}'
# 202 Accepted
# {"thread_id": "<thread_id>", "status": "running"}
```

**3. Poll the run** until `status` is `completed` or `failed`:

```bash
curl http://127.0.0.1:8000/research/<thread_id>
# {"thread_id": "...", "status": "completed", "topic": "...", "outline": {...},
#  "report": {...}, "version": 1, "errors": [], "error": null}
# a failed run: "error": {"code": "RUN_FAILED", "message": "run failed; details are in the server log"}
```

`status` is read from the run's checkpoint and is one of:

| Status              | Meaning                                                            |
|---------------------|--------------------------------------------------------------------|
| `awaiting_approval` | The outline is ready and waits for step 2; nothing runs until then. `report` lists the planned sections, with no claims |
| `running`           | Search, reading, writing and verification are in progress          |
| `completed`         | The run finished; `report` holds the report                        |
| `failed`            | The run raised an error (`error.code` `RUN_FAILED`), or stopped when the server did (`RUN_STOPPED`); details are in the server log and `outline` is kept |

The report is checked for citation integrity before it is returned: if a claim cites a source the report does not hold, `report` is `null` and `error.code` is `INTEGRITY_FAILED` (status and outline are still returned; the details are in the server log). `GET /health` returns `{"status": "ok"}`.

Once the run is `completed`, ask for changes to the report (T018/T020); only the affected sections are re-researched, and the call returns when they are done:

```bash
curl -X POST localhost:8000/research/<thread_id>/feedback -H 'content-type: application/json' \
     -d '{"instruction": "Make section 2 more detailed"}'     # 200 {"thread_id", "change", "run"}
```

- `change` says how the request was handled: `change_type` (`add_subtopic`, `expand_section`, `replace_sources` or `unsupported`), the target `section_ids`, `status` (`applied`, `partial`, `failed` or `unsupported`) and which sections were `updated` or `kept`. `run` is the updated run (`report`, `version` +1 when a section changed), as `GET /research/{thread_id}` returns it from then on.
- Add `"section_id"` to fix the target section; otherwise it is found from the instruction ("section 3").
- A run that is still waiting for its outline, running, or failed gets `409`. If the update fails (e.g. a provider error), the run goes back to its previous report, still `completed`, and the same request can be sent again.

Then chat with the finished report (T036):

```bash
curl -X POST localhost:8000/kb/<thread_id>/ingest              # 200 {"report_id", "sections", "chunks", "embeddings"}
curl -X POST localhost:8000/chat/<thread_id> -H 'content-type: application/json' \
     -d '{"question": "How fast are EV sales growing?"}'        # 200, with a new session_id
curl -X POST localhost:8000/chat/<thread_id> -H 'content-type: application/json' \
     -d '{"question": "And in 2024?", "session_id": "<session_id>"}'   # follow-up in the same conversation
```

- Ingest works once the run is `completed` and puts in only its verified sections; call it again to replace the earlier version.
- A chat reply has `answer` (plain text with citation numbers; escape it when rendering), `citations` (for each number: section and sources), `status` (`answered` or `not_found`, with `answer` "I don't know: the report doesn't cover that."), `reason` for `not_found`, and `standalone_question` (what a follow-up was rewritten to). Omit `session_id` to start a conversation; send the returned one with follow-ups. A session stays with the report it started on.

At most 8 runs can execute at once (`MAX_ACTIVE_RUNS` in `api/runs.py`): a run counts while its planner runs (step 1) and from its outline decision until it finishes (step 2). Runs waiting for approval don't count. Beyond the cap, steps 1 and 2 return `429`.

Every error response has the same body (`api/errors.py`); `fields` appears only on `422`:

```json
{"error": {"code": "VALIDATION_ERROR",
           "message": "The request is invalid; see fields.",
           "fields": [{"loc": ["body", "topic"], "message": "String should have at least 1 character"}]}}
```

| Status | `code`                  | When |
|--------|-------------------------|------|
| `404`  | `NOT_FOUND`             | Unknown `thread_id` (GET or outline decision) or unknown route |
| `405`  | `METHOD_NOT_ALLOWED`    | Wrong HTTP method; see the `Allow` header |
| `409`  | `RUN_CONFLICT`          | Outline decision for a run that is not waiting for one (already approved, running or finished); ingesting a run that hasn't completed or has no verified section; feedback for a run that isn't completed or is already executing |
| `409`  | `NOT_INGESTED`          | Chat about a run whose report hasn't been ingested yet (`POST /kb/{thread_id}/ingest` first) |
| `409`  | `REINGEST_REQUIRED`     | The report was ingested with another embeddings model; ingest it again |
| `409`  | `SESSION_CONFLICT`      | The chat `session_id` belongs to another report; omit it to start a new session |
| `422`  | `VALIDATION_ERROR`      | Invalid body: for step 1 a missing, non-string, blank or > 500-character `topic`; for step 2 an unknown `decision`, `edit` without sections, `approve` with sections; unknown fields in either. `fields` gives each location and pydantic's reason, without the submitted value |
| `429`  | `TOO_MANY_RUNS`         | 8 runs are already executing; try again later |
| `500`  | `INTERNAL_ERROR`        | A bug; the traceback is in the server log |
| `502`  | `PLANNER_ERROR`         | The planner returned an unusable outline after its retries |
| `502`  | `ANSWER_ERROR`          | The chat LLM didn't return a usable answer |
| `502`  | `PROVIDER_ERROR`        | The LLM provider failed (network, 5xx...) |
| `503`  | `PROVIDER_RATE_LIMITED` | The LLM provider still answered `429` after `LLM_MAX_RETRIES` backoff retries; wait for `Retry-After` (the provider's value, else 60 s) |
| `503`  | `PROVIDER_AUTH_FAILED`  | The LLM provider refused the key or account (`401`/`403`: bad key, API not enabled, region or billing); retrying won't help until it is fixed |
| `503`  | `CONFIG_ERROR`          | A required API key is missing; the message names the variable (e.g. `GROQ_API_KEY`) |
| other  | `HTTP_ERROR`            | Any other HTTP error raised by the framework itself (none expected today) |

Messages are fixed text, so provider responses, URLs and LLM output never reach the client; details are in the server log. `502`/`503` provider errors come from step 1 (the planner runs inside the request), from feedback requests, and from the ingest and chat routes. A provider failure later in the run (search, writer, verify run in the background) ends the run as `failed` with `error.code` `RUN_FAILED`; the cause is in the server log.

Treat the `code` values as the API contract: clients should branch on `code` (and `Retry-After`), not on `message`.

**Migrating from the old error body:** before T022, errors were `{"detail": "..."}` (and FastAPI's list for `422`). Read `error.code` / `error.message` instead of `detail`, and `error.fields` instead of the `422` list. `RunResponse.error` changed from a string to the same `{code, message}` object.

## Run the UI

The Streamlit UI calls the API, so start both (two terminals):

```bash
uv run uvicorn api.main:app        # API on http://127.0.0.1:8000
uv run streamlit run ui/app.py     # UI on http://localhost:8501
```

The UI finds the API through `API_URL` and needs no LLM or search keys itself. Run it from the project root so Streamlit reads `.streamlit/config.toml`, which keeps it on **localhost only** (`server.address = 127.0.0.1`; the API behind it has no authentication) and turns off usage statistics. Reports show only sections that passed verification. Pages:

| Page       | What it does                                                                 |
|------------|------------------------------------------------------------------------------|
| Research   | Enter a topic, review the planned outline and approve it, or edit it first (rename, reorder, remove or add sections and subtopics), then follow progress until the report is ready |
| Report     | The report with clickable citations (each number opens its source) and a Markdown download; paste a run ID to open an earlier run. Once it is ready, **Request a change** ("Make section 2 more detailed", "Replace the weak sources in section 3"): only the affected sections are redone, the result is shown and the updated sections are marked "(updated)" |
| Analysis   | Placeholder until T030                                                       |
| Chat       | Add a finished report to the knowledge base, then ask about it: the conversation is kept (follow-ups like "and in 2024?" work), every answer's citations are shown as chips (the report section, plus its sources as links), "I don't know" answers say why, and "New conversation" starts over |
| Evaluation | Placeholder until T044-T046                                                  |

## End-to-end tests

`tests/e2e/` drives the real Streamlit UI in Chromium (Playwright) against the real API
server. Only the research agent's nodes are stubs (`tests/e2e/stub_app.py`), so the
tests are deterministic, need no keys and make no LLM, search or tracing calls. They
cover the outline review and approval flow, progress, the report with linked citations,
the Markdown download, opening a run by ID, escaping of user/model text, and every
error state (provider error while planning, failed run, run with no verified section,
unknown run ID, unreachable API).

```bash
uv run playwright install chromium    # once
uv run pytest -m e2e                  # starts the API and UI on free ports, ~20 s
uv run pytest -m e2e --headed         # watch the browser
```

Plain `uv run pytest` skips them (`-m "not e2e"` in `pyproject.toml`).

## Contributing

- `main` is protected: work on a branch and open a pull request.
- Add dependencies with `uv add <package>` (or `uv add --dev <package>`), then mirror them in `requirements.txt`.
- Never commit secrets. `.env` is git-ignored.
