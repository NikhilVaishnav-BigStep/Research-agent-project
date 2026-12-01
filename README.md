# ResearchPilot

A multi-agent research and insights platform: give it a topic and it plans, searches, reads and writes a cited research report, then lets you steer it, analyse it and chat with it. See [docs/Project_Brief.md](docs/Project_Brief.md) for the full brief.

## Project layout

| Folder    | Purpose                                                               |
|-----------|-----------------------------------------------------------------------|
| `core/`   | Shared building blocks: config loader, data models, LLM factory, LangSmith run tagging |
| `agents/` | LangGraph agents (research/report agent, analysis agent)              |
| `tools/`  | Agent tools: web search, page fetching, content extraction            |
| `kb/`     | Knowledge base: chunking, embeddings, vector store, RAG chatbot       |
| `api/`    | FastAPI backend: start a research run, poll its status and report     |
| `ui/`     | User interface                                                        |
| `eval/`   | Evaluation: test topics, metrics, version comparison                  |
| `tests/`  | Unit tests                                                            |
| `docs/`   | Project documentation                                                 |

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
| `GROQ_API_KEY`      | –                         | Required when using Groq                     |
| `GROQ_MODEL`        | `llama-3.3-70b-versatile` | Groq model name                              |
| `GOOGLE_API_KEY`    | –                         | Required when using Gemini                   |
| `GEMINI_MODEL`      | `gemini-2.5-flash`        | Gemini model name                            |
| `SEARCH_PROVIDERS`  | `tavily,ddgs`             | Search providers in fallback order: `tavily`, `ddgs` |
| `SEARCH_TIMEOUT`    | `10`                      | Max seconds per provider before falling back |
| `TAVILY_API_KEY`    | –                         | Tavily key; Tavily is skipped when empty     |
| `CHECKPOINT_DB`     | `data/checkpoints.sqlite` | SQLite file for paused/resumable runs (relative to project root) |
| `CACHE_ENABLED`     | `true`                    | Cache search results and fetched pages on disk |
| `CACHE_DB`          | `data/cache.sqlite`       | SQLite file for the cache (relative to project root) |
| `CACHE_TTL_HOURS`   | `168`                     | Cached entries older than this are fetched again |
| `LANGSMITH_TRACING` | `false`                   | Enable LangSmith tracing                     |
| `LANGSMITH_API_KEY` | –                         | Required when tracing is enabled             |
| `LANGSMITH_PROJECT` | `research-pilot`          | LangSmith project name                       |
| `APP_VERSION`       | `v1`                      | Version tag added to every traced run        |

## Using the LLM

Always get chat models from the factory so the provider can be swapped through config:

```python
from core.llm import get_llm

llm = get_llm()                      # provider/model from .env
llm = get_llm("gemini")              # or pick a provider explicitly
```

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

### Disk cache

Search results and fetched page text are cached in `data/cache.sqlite` (`CACHE_DB`), so re-running a topic during development or evaluation spends no search quota and downloads nothing again until entries are older than `CACHE_TTL_HOURS` (7 days). Only full answers from the first search provider and readable pages are cached; short, empty, failed and fallback answers are retried. References show when each page was actually downloaded. Turn it off with `CACHE_ENABLED=false`, or manage it from the command line:

```bash
uv run python -m tools.cache stats                       # entries per namespace
uv run python -m tools.cache clear                       # empty it (or --namespace search|page)
uv run python -m tools.cache prune                       # delete expired entries
```

Clear the `search` namespace when you want fresh results for a query before the TTL runs out.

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

**2. Approve or edit the outline.** The run then continues in the background (search → read → write → verify):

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
```

`status` is read from the run's checkpoint and is one of:

| Status              | Meaning                                                            |
|---------------------|--------------------------------------------------------------------|
| `awaiting_approval` | The outline is ready and waits for step 2; nothing runs until then. `report` lists the planned sections, with no claims |
| `running`           | Search, reading, writing and verification are in progress          |
| `completed`         | The run finished; `report` holds the report                        |
| `failed`            | The run raised an error, or stopped when the server did; `error` explains briefly (details are in the server log) and `outline` is kept |

The report is checked for citation integrity before it is returned: if a claim cites a source the report does not hold, `report` is `null` and `error` says so (status and outline are still returned; the details are in the server log). `GET /health` returns `{"status": "ok"}`.

At most 8 runs can execute at once (`MAX_ACTIVE_RUNS` in `api/runs.py`): a run counts while its planner runs (step 1) and from its outline decision until it finishes (step 2). Runs waiting for approval don't count. Beyond the cap, steps 1 and 2 return `429`.

Error responses:

| Code  | When                                                                   |
|-------|------------------------------------------------------------------------|
| `404` | Unknown `thread_id` (GET or outline decision)                          |
| `409` | Outline decision for a run that is not waiting for one (already approved, running or finished) |
| `422` | Invalid body: for step 1 a missing, non-string, blank or > 500-character `topic`; for step 2 an unknown `decision`, `edit` without sections, `approve` with sections; unknown fields in either |
| `429` | 8 runs are already executing; try again later                         |
| `502` | The planner returned an unusable outline after its retries, or the LLM provider failed (network, rate limit...); fixed message, details in the server log |
| `503` | A required API key is missing (e.g. `GROQ_API_KEY`); the message names the variable |

## Contributing

- `main` is protected: work on a branch and open a pull request.
- Add dependencies with `uv add <package>` (or `uv add --dev <package>`), then mirror them in `requirements.txt`.
- Never commit secrets. `.env` is git-ignored.
