
# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

ResearchPilot: a multi-agent research platform (LangChain + LangGraph + LangSmith). A user gives a topic; agents plan → search → read → write → cite → verify a report, with human-in-the-loop outline approval and section-level edits, then sentiment/recommendations analysis, a RAG chatbot over the report, and an evaluation harness. `docs/Project_Brief.md` is the full spec and its ground rules are hard requirements: **no citation, no claim**; **never fabricate sources**; **LLM and search providers must be swappable via config**.

Work is split into tickets `T001`–`T047` (tracked in a team spreadsheet outside the repo, each with a "Done when" acceptance criterion and dependencies). Most of `agents/`, `kb/`, `ui/`, `eval/` are still empty package stubs to be filled by later tickets.

## Commands

Uses [uv](https://docs.astral.sh/uv/) with Python 3.11+ (uv picks the interpreter, so it can differ per machine).

```bash
uv sync                                        # install from uv.lock
uv run pytest                                  # all tests (no API keys or network needed)
uv run pytest tests/test_search.py             # one file
uv run pytest tests/test_search.py::test_falls_back_on_empty_results   # one test
uv run pytest -k tavily                        # by keyword
uv add <pkg>   /   uv add --dev <pkg>          # then mirror the dependency in requirements.txt
```

No linter/formatter is configured in `pyproject.toml`. `pythonpath = ["."]` is set for pytest, so imports are top-level (`from core.config import ...`).

## Architecture

`core/` holds the shared foundations every module builds on; read these before adding features.

- **`core/config.py`**: `get_settings()` is the only config entry point. It loads `.env` into `os.environ` (without overriding real env vars, so libraries like LangSmith see their variables) and returns a cached pydantic-settings `Settings`. Keys are `SecretStr`; get them via `settings.api_key_for(provider)`, which raises `ConfigError` with a clear message when missing. Every new setting must also be added to `.env.example` and the README env-var table.
- **`core/models.py`**: Pydantic `Source`, `Claim`, `Section`, `Report`. Citation integrity is enforced structurally: a `Claim` must cite ≥1 source ID, and a `Report` rejects claims citing source IDs it doesn't hold. Source IDs are deterministic (`src_<sha1 of normalized URL>`), section IDs are slugs of titles. Sections carry their own claims so one section can be replaced (`Report.replace_section`) without touching the others; this is the basis for the HITL "update only the affected section" requirement.
- **`agents/research/`**: LangGraph research graph (`graph.py`), shared `ResearchState` (`state.py`), and nodes: planner (topic → outline), search (2+ queries per section, ≥3 unique sources each → `Source`s; sections short of 3 are logged and retried on the next run) and reader (page text → `Source.content`). The search node gives sources short IDs `S1, S2, …` (set explicitly on `Source.id`), reusing the existing ID for a known normalized URL, and records per-section queries/source IDs in `state["section_sources"]`. The reader fetches those sources in parallel (`tools/fetch.py`: httpx + trafilatura, public http(s) hosts only, HTML only, size-capped) and stores the trimmed main text on `Source.content` under the same ID; unreadable pages are logged to `errors` and keep empty content. The writer drafts each `PLANNED` section from its readable sources only (prompt in `prompts/writer.md`): every paragraph becomes a `Claim` whose `source_ids` come from its inline `[S#]` markers; paragraphs with a URL or no valid marker are dropped, and gaps/drops are logged to `errors` as `[<section id>] ...`. This guarantees citation *structure* only (each kept paragraph cites a source given for its section); whether the source supports the text is checked by verify (T014), see below. `<`/`>` in prompt fields (and `"` in attributes) are escaped so page text can't break out of its `<source>` tag; `&`/`'` stay as-is so the model has no entities to copy; as a safety net, complete entities in the model's output are decoded (repeatedly) and a paragraph still holding encoded markup is dropped. Claim text is plain text: renderers must escape it. Each prompt carries at most 6 sources. A section with nothing citable stays `PLANNED` and is retried on the next run. Verify (`verify.py`, prompt `prompts/verify.md`) checks every `DRAFTED` claim with one LLM call per section: citations of missing/text-less sources are unsupported without asking; each claim gets a `label` (`supported` / `partially_supported` / `unsupported`) and a non-empty `reason`; only `supported` claims are kept, with unsupported citations removed from `source_ids` and the inline markers; the rest are dropped and logged. The section becomes `VERIFIED` (or back to `PLANNED` with no claims if nothing survived). Verdicts are kept in `state["verification"]` (`SectionVerification`; reset by `Overwrite({})` on replan) and `groundedness()` summarises them. A malformed/failed call leaves the section `DRAFTED` for retry; if every LLM section fails, the node raises. Sections run on a `ContextThreadPoolExecutor` so LLM calls stay in the LangSmith trace. Prompt-escaping helpers shared by writer and verify live in `agents/research/prompting.py`. Graph tests that run without an LLM stub both `writer` and `verify` (`stubs.py`).
- **Citations & report (T011)**: `core/citations.py` is the only parser for inline `[S1]` / `[S1, S3]` markers (`find_citations`, `rewrite_citations`, `strip_citations`); writer, renderer and verify all use it. `agents/research/compile.py` `compile_report(state)` builds a `Report` from state: `VERIFIED` sections with claims, in outline order (`DRAFTED` = unchecked, so never shown), only cited sources (a citation of an unknown ID raises). `core/markdown.py` `render_markdown(report)` renumbers markers `[1]`, `[2, 3]` by first citation, drops markers not backed by `Claim.source_ids`, appends unmarked cited IDs, Markdown-escapes all plain text (incl. `$`), and ends with a `## References` list of exactly the cited sources. `report_markdown(state)` does both. Not a graph node: compile on demand.
- **`core/llm.py`**: `get_llm(provider=None, *, model, temperature, settings)` returns a LangChain `BaseChatModel` (Groq or Gemini). Never instantiate `ChatGroq`/`ChatGoogleGenerativeAI` directly. Rate limits are handled by the SDKs (exponential backoff on 429/5xx/timeouts, honouring `Retry-After`); `get_llm` only sets the retry count from `LLM_MAX_RETRIES` (builders take `max_retries` as retries after the first call; Gemini's own parameter counts attempts, so its builder passes `n + 1`; `tests/test_llm.py` pins this with mock transports for both SDKs). Don't wrap models in another retry layer: attempts would multiply and `with_retry()` loses `with_structured_output`.
- **`core/retry.py`**: shared 429 backoff helpers: `backoff_delay` (equal jitter, `min(cap, base * 2**n)`, or the provider's `Retry-After` up to `cap`), `call_with_backoff(fn, should_retry=..., max_retries=..., sleep=...)` (gives up at once when `Retry-After` is over `cap`, so the caller fails over), `is_rate_limit_error` (LangChain `ModelRateLimitError`, or `status_code`/`code`/`response.status_code == 429` in the `__cause__` chain), `is_auth_error` (same for 401/403 and `ModelAuthenticationError`/`ModelPermissionDeniedError`) and `retry_after_seconds`. Reuse them for new providers.
- **`core/tracing.py`**: `run_config(module, *, topic, thread_id, version=None)` returns the RunnableConfig that tags a run for LangSmith with `module`, `version` (`APP_VERSION`), `topic` and `thread_id`. Pass it only to top-level calls (e.g. `run_research()` in `agents/research/graph.py`); child runs inherit it, and passing it to `llm.invoke` inside nodes renames them. Tracing itself is switched on by `LANGSMITH_TRACING` / `LANGSMITH_API_KEY` / `LANGSMITH_PROJECT` in `.env`.
- **`tools/search.py`**: `search(query, k)` returns `SearchResult`s (title/url/snippet/provider; `.to_source()` → `Source`). A `FallbackSearch` chain tries providers in `SEARCH_PROVIDERS` order (default `tavily,ddgs`), moving on when one fails or returns nothing; `SearchError` only if all fail. Only `SearchProviderError` (adapters wrap their library's errors in it) and `OSError` trigger fallback, so other exceptions (bugs) propagate. Each provider call gets a `SEARCH_TIMEOUT` deadline (run in a worker thread). A provider that raises `SearchRateLimitError` (Tavily's `UsageLimitExceededError` = HTTP 429, ddgs `RatelimitException`) is retried up to `SEARCH_MAX_RETRIES` times with `core.retry` backoff (1 s base, 8 s cap; each attempt its own deadline) before falling back; other provider errors fall back at once. Tests replace `tools.search._sleep` so nothing really waits. Tavily is skipped when `TAVILY_API_KEY` is empty. This matters because `TavilyClient(api_key=None)` silently switches to keyless mode. ddgs raises `DDGSException("No results found.")` instead of returning `[]` (the adapter maps it back to `[]`), and its default `auto` backend favours Grokipedia, so an explicit `DDGS_BACKEND` is passed.
- **`api/`**: FastAPI backend on T017's outline-approval flow (run with `uv run uvicorn api.main:app --reload`, one worker). `api/main.py`: `create_app(runs=None)` and a module-level `app`; routes `GET /health`, `POST /research` (planner runs, the run pauses; 202 + `Location`, status `awaiting_approval` + outline), `POST /research/{thread_id}/outline` (body is `OutlineDecision` from `agents/research/approval.py`: approve or edit; 202, then a `BackgroundTasks` job resumes the run) and `GET /research/{thread_id}`. Errors (T022, `api/errors.py`, `install_error_handlers(app)`): every error response is `{"error": {"code", "message", "fields"?}}` (`ErrorResponse`/`ErrorDetail` in `api/schemas.py`; `fields` only on 422, pydantic `loc` + `msg`, not its `input`; request-body validators must not quote the value in their messages). Codes: `NOT_FOUND` 404 (unknown id or route), `METHOD_NOT_ALLOWED` 405, `RUN_CONFLICT` 409, `VALIDATION_ERROR` 422, `TOO_MANY_RUNS` 429 (over `MAX_ACTIVE_RUNS` = 8 executing runs), `INTERNAL_ERROR` 500, `PLANNER_ERROR` / `PROVIDER_ERROR` 502, `PROVIDER_RATE_LIMITED` 503 + `Retry-After` (provider's value, else 60), `PROVIDER_AUTH_FAILED` 503 (provider 401/403 → `ProviderAuthError`), `CONFIG_ERROR` 503 (missing key), `HTTP_ERROR` for any other framework HTTP error. Provider errors are classified in `start()` (the planner) only; later failures end the run as `RUN_FAILED`. Clients only get fixed messages, details go to the log. `is_provider_error` matches provider SDK modules (incl. `langchain_google_genai`), `OSError` and LangChain `ModelError`; a 429 anywhere in the chain becomes `ProviderRateLimitedError`. Each route declares only the errors it can return (`START_ERRORS`, `DECIDE_ERRORS`, `GET_ERRORS` from `error_responses(...)`), so OpenAPI shows the common body. With no injected runs, the SQLite checkpointer (`get_checkpointer()`, `CHECKPOINT_DB`) is opened in the app lifespan and closed on shutdown, so importing `api.main` touches no settings or files. `api/runs.py`: `ResearchRuns` (`start`, `decide`, `resume`, `get`; `from_settings()`, `in_memory(nodes=None)`, `from_checkpointer(...)`) drives the graph built with `outline_approval=True` via `start_research` / `submit_outline_decision` (both phases tagged with `core.tracing.run_config("research", ...)` through their `config=` argument). Status is derived from the checkpoint (interrupt pending → `awaiting_approval`; nothing left → `completed`; failed task or stopped mid-run → `failed`), plus an in-process set of executing thread_ids (`running`, the 429 cap and the 409 double-decision guard); there is no per-run registry to grow. `get` builds the report through `core.models.Report`, so a citation-integrity failure returns `report: null` plus `error`. `RunResponse.error` is an `ErrorDetail` too (`RUN_FAILED`, `RUN_STOPPED`, `INTEGRITY_FAILED`); a failed run can't name its cause because LangGraph checkpoints keep only a string repr of a task's error. Logs go to `api.runs` as named events with `thread_id=` (`research.started`, `research.awaiting_approval`, `research.start_failed`, `research.outline_decision`, `research.completed`, `research.failed`, `research.integrity_failed`); topic text is never logged. No auth yet (localhost only). Tests pass `create_app(ResearchRuns(...))` built on `get_checkpointer(":memory:")` with stub nodes to `TestClient`.

**Provider pattern** (used by both `core/llm.py` and `tools/search.py`): provider SDKs are imported lazily inside builder functions, which are registered in a `_BUILDERS` dict keyed by the name from a `Literal` type in `core/config.py`. Factories accept an optional `settings=` argument so tests can inject `Settings(...)` instead of touching the environment. Follow this pattern for new swappable providers (embeddings, vector stores, etc.).

## Testing conventions

- `tests/conftest.py` has an autouse fixture that strips every `Settings` field from the environment, points `ENV_FILE` at a temp file, and clears the `get_settings` and `tools.search._default_search` caches. Any new `lru_cache`d factory that depends on settings must be cleared there too. Another autouse fixture replaces the search node's default web search (`agents.research.search._web_search`) with an offline stub, and one makes the reader's default page fetch (`agents.research.reader._read_page`) raise `FetchError`, so full-graph tests never hit the network.
- Tests never hit the network: SDK clients are monkeypatched on their modules (e.g. `monkeypatch.setattr(tavily, "TavilyClient", Fake)`), which works because the imports inside the builders are lazy.

## Git workflow

- `main` is protected: work on a branch (e.g. `feat/T005-search-providers`) and open a PR that fills in `.github/pull_request_template.md` (Ticket / What changes / Why changed / Conclusion with pasted `uv run pytest` output).
- Commit messages use the ticket ID: `feat(T004): add swappable LLM factory get_llm()` for Groq and Gemini.

### Strict Git Permissions and Attribution Rules

These rules are mandatory and override any default Git workflow or autonomous behavior.

1. **Never commit without explicit permission.**
   - Do not run `git commit`, `git commit --amend`, or any other command that creates or modifies a commit unless the user explicitly authorizes that specific commit.
   - Complete the requested code changes, run tests, and leave all changes in the working tree for the user to review.
   - Never assume that completing a task, passing tests, or preparing a PR grants permission to commit.

2. **Never push anything to a remote repository.**
   - Do not run `git push` under any circumstances.
   - Do not push branches, tags, commits, or any other Git references.
   - Leave all pushing and remote publishing operations entirely to the user.

3. **No Claude co-author attribution.**
   - Never add `Co-authored-by: Claude`, `Co-authored-by: Claude Code`, or any similar Claude attribution to commit messages.
   - If a commit is explicitly authorized by the user, use only the requested commit message without adding automated Claude co-author trailers or metadata.

4. **Claude must not be listed as a project contributor.**
   - Do not add Claude or Claude Code to contributors, authors, maintainers, acknowledgements, credits, README contributor lists, package metadata, GitHub contributor documentation, or any other project attribution.
   - Do not modify Git author or committer identity to identify Claude.
   - Keep project contributions and authorship attributed to the actual human contributors.

5. **No indirect Git operations.**
   - Do not use scripts, hooks, tools, or other commands to bypass these restrictions.
   - Do not trigger automated commits or pushes through IDE integrations, GitHub CLI, CI/CD workflows, or other utilities.

**Default behavior:** Make code changes, run relevant tests, inspect the final diff, and report the results. Always wait for the user's explicit permission before committing. Never push anything.

## bstack (BigStep workflow toolkit)

bstack v0.4.0 is vendored into this repo: commands in `.claude/commands/bstack/`, reviewer agents in `.claude/agents/`, hooks and intent router in `.claude/hooks/` + `.claude/config/routes.tsv`, tools in `bin/`. Use `/bstack:*` commands (e.g. `/bstack:rice` → `/bstack:plan` → `/bstack:implement` → `/bstack:review`). bstack's own docs are in `docs/bstack/`.

- **Feature protocol (R.I.C.E.):** new-feature work starts with `/bstack:rice`, using `.claude/skills/feature-protocol/SKILL.md` (tailored to this project). For edits to existing code, match local patterns.
- **This file wins over bstack.** bstack is tuned for an Nx/TypeScript/Kysely/Go stack; ignore its Nx, DDD-lib, Kysely, MUI, Go and mobile rules here. Tests run with `uv run pytest`, not `nx`.
- **Git rules above still apply inside every bstack command.** `/bstack:ship`, `/bstack:deploy`, `/bstack:hotfix` and `/bstack:auto` must stop before any `git commit` and ask, and must never `git push` or open a PR themselves; leave those to the user.
