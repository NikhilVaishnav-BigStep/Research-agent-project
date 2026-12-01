# Plan: Research API (FastAPI skeleton, POST /research, GET /research/{id})

> **Updated after PR #15 review:** the design now runs on T017's outline approval. See "PR #15 review changes" at the end; it supersedes D3's pause mechanism, D4's in-memory storage and the `interrupt_after` task below.

Ticket: **T012**. Branch: `feat/T012-research-api`.

## R — Role
Senior Python / LLM-systems architect for a LangGraph multi-agent app. `core/` is the shared foundation (config, models, llm, tracing); never duplicate it. Config only via `core.config.get_settings()`; LLMs only via `core.llm.get_llm()`; search only via `tools.search.search()`. Report data flows through `core.models`; section edits go through `Report.replace_section`.

extras: none

## I — Intent
Done when: **POST /research starts a run and returns `thread_id` + outline; GET /research/{id} returns run status and the report.** Plus the defaults: ticket traceability (`feat(T012): ...`, PR template), no citation no claim, never fabricate sources, swappable providers, offline pytest evidence with `uv run pytest` green.

extras: none

## C — Context
Locked stack (LangChain + LangGraph, Groq/Gemini via `get_llm`, Tavily→ddgs via `tools.search`, pydantic v2, pydantic-settings + `.env`, LangSmith, pytest); FastAPI is the brief §7 backend under `api/`. `docs/Project_Brief.md` is the source of truth. Forbidden list from `.claude/skills/feature-protocol/SKILL.md` applies.

extras: none

## E — Enforcement
1. Source of truth: `docs/Project_Brief.md` wins.
2. Citation integrity: every claim cites ≥1 real source ID held by the report.
3. No fabricated sources.
4. Provider pattern for new external services.
5. Single config entry point: `get_settings()`; new settings in `.env.example` + README.
6. Section independence.
7. Offline tests: no keys, no network.
8. Git rules from `CLAUDE.md`: no commit without explicit permission, never push, no Claude attribution.

extras: none

## Input
Typed feature (D1): "FastAPI: skeleton, POST /research, GET /research/{id}: Start a run (returns thread_id + outline) and poll status/report." No Jira/Linear ticket fetched. No prior spec, brainstorm, `TODOS.md` or `docs/solutions/` entry exists.

## Rollback Path
Everything is additive: a new `api/` package, a new optional `interrupt_after=None` keyword on `build_research_graph` (default keeps today's behaviour), new deps. Rollback = revert the PR. No data migration, no persisted state (in-memory checkpointer), no change to existing call sites. Two-way door.

## Scope Decisions
- **Minimum viable scope:** two endpoints + a health check, in-memory run storage, background completion, offline tests, docs. No auth, no CORS, no approve/edit endpoints (T017), no persistent checkpointer.
- **D2 complexity gate (10 files) — keep scope.** New code is 3 small `api/` modules + 1 test file; the other 6 files are 1–3 line dependency/doc edits.
- **D3 execution model — pause after planner.** The graph is compiled with LangGraph's built-in `interrupt_after=["planner"]`. POST invokes until the pause (planner done, outline in state), returns `thread_id` + outline, then a FastAPI `BackgroundTasks` job resumes the same thread with `graph.invoke(None, config)`. Verified locally: after the first invoke `get_state(cfg).next == ("search",)`; after resume `next == ()`. This pause point is where T017 outline approval plugs in (replace auto-resume with an approve endpoint).
- **D4 storage — in-memory now.** `InMemorySaver(serde=checkpoint_serde())` (reuses T006's allow-listed serializer). The checkpointer goes in through `ResearchRuns(graph)` (and `create_app(runs)`), so a SQLite/Postgres checkpointer is a later swap without touching routes. Consequence: runs are lost on restart and the server must run with **one worker**.
- **Existing coverage:** `run_research()` (T038) does a single blocking invoke, so the API calls the graph directly but reuses `core.tracing.run_config` for both invokes so both phases share module/version/topic/thread_id tags.

## Affected Apps / Libs
| Area | Change | Blast radius | Reversibility |
|---|---|---|---|
| `api/` (new) | FastAPI app, schemas, run service | New surface only; nothing imports it | Two-way (delete package) |
| `agents/research/graph.py` | `interrupt_after` keyword passed to `compile()`, validated like `nodes` | All graph callers; default `None` = unchanged behaviour, covered by existing tests | Two-way |
| `pyproject.toml`, `requirements.txt`, `uv.lock` | `fastapi`, `uvicorn` (runtime); `httpx` (dev, for `TestClient`) | Install size only | Two-way |
| `README.md`, `CLAUDE.md` | Run instructions + architecture bullet | Docs | Two-way |

- **Two-week smell test:** the in-memory run registry and single-worker limit are deliberate shortcuts (D4); they are labelled in code comments and README so nobody deploys with `--workers 4` by accident.
- **Ownership:** backend/API owner for this ticket; on-call is the team (no production deploy yet).
- No DDD/Nx boundaries apply (Python repo).

## Architecture Diagram
```
Client ──POST /research {topic}──▶ api.main (FastAPI, sync route → threadpool)
                                     │
                                     ├─ ResearchRuns.start(topic)
                                     │     thread_id = uuid4
                                     │     cfg = run_config("research", topic, thread_id)   (LangSmith tags)
                                     │     graph.invoke(new_research_state(topic), cfg)
                                     │        START → planner ──(interrupt_after)──▶ PAUSE  [checkpoint: InMemorySaver]
                                     │     outline = graph.get_state(cfg).values["outline"]
                                     │     registry[thread_id] = running
                                     │        PlannerError ─▶ 502   ConfigError ─▶ 503   (nothing registered)
                                     ├─ BackgroundTasks.add_task(ResearchRuns.resume, thread_id)
                                     └─ 202 {thread_id, status: running, outline}   Location: /research/{thread_id}

  (after response) ResearchRuns.resume(thread_id)
        graph.invoke(None, cfg): search → reader → writer → verify → END  [checkpoint]
        success ─▶ registry = completed
        any exception ─▶ registry = failed + "Type: message", logger.exception  (background job must not die silently)

Client ──GET /research/{thread_id}──▶ ResearchRuns.get(thread_id)
        snapshot = graph.get_state(cfg); empty values ─▶ 404
        report = core.models.Report(topic, sections in outline order, sources)   (citation integrity re-checked)
           integrity ValidationError ─▶ report = null, error = "report failed citation integrity: ..."
        200 {thread_id, status, topic, outline, report, version, errors, error}

Logs (logger "api.runs", every line carries thread_id): research.started, research.outline_ready,
research.completed, research.failed, research.integrity_failed
```

## Tasks

1. **Graph: optional pause point** (sequential, first)
   - Modify `agents/research/graph.py`: add `interrupt_after: Sequence[str] | None = None` to `build_research_graph`, validate with `_check_node_names("interrupt_after", ...)` (accepts a sequence), pass to `builder.compile(...)`. Update docstring.
   - Tests (`tests/test_research_graph.py`): pauses after planner with a checkpointer (`next == ("search",)`), resumes to the end with `invoke(None, cfg)`, unknown node name raises `ValueError`, default `None` unchanged.
   - Completeness: 9/10.

2. **Dependencies** (parallel with 1)
   - `uv add fastapi uvicorn`; `uv add --dev httpx`; mirror in `requirements.txt` (runtime + dev sections).
   - Tests: none (covered by 4).
   - Completeness: 10/10.

3. **API package** (after 1, 2)
   - Create `api/schemas.py`:
     - `ResearchRequest`: `topic: str` with `min_length=1`, `max_length=500`, whitespace stripped (blank → 422).
     - `RunStatus = Literal["running", "completed", "failed"]`.
     - `StartResponse`: `thread_id`, `status`, `outline: Outline`.
     - `RunResponse`: `thread_id`, `status`, `topic`, `outline: Outline | None`, `report: Report | None`, `version: int`, `errors: list[ErrorRecord]`, `error: str | None`.
   - Create `api/runs.py`: `ResearchRuns(graph)` service.
     - `start(topic) -> tuple[str, Outline]`: uuid4 thread_id, `run_config(...)`, first invoke, read outline from `get_state`, register `running` (under a `threading.Lock`). Planner/config errors propagate unregistered.
     - `resume(thread_id)`: `invoke(None, cfg)`; marks `completed`, or `failed` with `f"{type(exc).__name__}: {exc}"` and `logger.exception`. This is the only `except Exception`, documented as a background-job failure recorder (not provider fallback, so the Forbidden rule does not apply).
     - `get(thread_id) -> RunResponse | None`: `get_state`; empty → `None`; builds `Report(topic, sections ordered by outline, sources)`. If `Report` raises `ValidationError` (citation integrity), return `report=None` and `error="report failed citation integrity: <msg>"` and log `research.integrity_failed` (review D4).
     - `ResearchRuns.in_memory(nodes=None)`: builds the graph with `InMemorySaver(serde=checkpoint_serde())` and `interrupt_after=["planner"]`.
     - Logging (review blocker 1): `logging.getLogger(__name__)`, events `research.started` (thread_id, topic length), `research.outline_ready` (thread_id, section count), `research.completed` (thread_id, version), `research.failed` (thread_id, error type, via `logger.exception`), `research.integrity_failed` (thread_id). Topic text is not logged.
   - Create `api/main.py`: `create_app(runs: ResearchRuns | None = None) -> FastAPI`; routes:
     - `GET /health` → `{"status": "ok"}`;
     - `POST /research` (**202 Accepted**, `Location: /research/{thread_id}` header, review D5) → `StartResponse` and `background_tasks.add_task(runs.resume, thread_id)`;
     - `GET /research/{thread_id}` → `RunResponse` or 404.
     - Exception handlers: `PlannerError` → 502, `ConfigError` → 503. Sync `def` routes, so blocking LLM calls run in FastAPI's threadpool. Module-level `app = create_app()`.
   - Tests: see table (task 4).
   - Completeness: 9/10 (no auth/CORS by scope).

4. **API tests** (after 3; can be written alongside 3)
   - Create `tests/test_api.py` using `fastapi.testclient.TestClient` and `ResearchRuns.in_memory(nodes={"planner": stubs.planner, ...})`. No keys, no network.
   - Completeness: 9/10.

5. **Docs** (parallel with 3–4)
   - `README.md`: "Run the API" section (`uv run uvicorn api.main:app --reload`, single worker, in-memory runs, example `curl` for both endpoints, status values).
   - `CLAUDE.md`: architecture bullet for `api/` (create_app, ResearchRuns, pause-after-planner, in-memory checkpointer, one worker).
   - No new settings → `.env.example` unchanged.
   - Completeness: 10/10.

6. **Verify** (last): `uv run pytest` green; manual smoke `uv run uvicorn api.main:app` + `curl` with the stub planner is not possible without code change, so smoke uses a real key only if the user provides one (optional, not required for Done).

## Data Layer
No database or migrations. Run state lives in LangGraph's `InMemorySaver` plus an in-process status registry; both are lost on restart (accepted in D4). Follow-up ticket: persistent checkpointer (SQLite per brief §7), passed in via `ResearchRuns(graph)`.

## Test Coverage Table
| Behavior | File | Type | Edge cases covered |
|---|---|---|---|
| Graph pauses after planner and resumes to END | `tests/test_research_graph.py` | unit | default `None` unchanged; unknown node in `interrupt_after` → `ValueError` |
| POST /research returns 202, uuid `thread_id`, outline, status `running`, `Location` header | `tests/test_api.py` | integration (TestClient) | outline topic equals stripped input; `Location == /research/{thread_id}` |
| GET while the run is paused/in progress shows `running` (review blocker 2) | `tests/test_api.py` | integration | app whose resume is a no-op: status `running`, outline present, sections `planned` with no claims |
| GET with a report that fails citation integrity → 200, `report: null`, `error` set (review D4) | `tests/test_api.py` | integration | writer node adds a claim citing an unknown source id; status/outline still readable |
| Named log events carry thread_id (review blocker 1) | `tests/test_api.py` | unit (caplog) | started / outline_ready / completed / failed; topic text absent from logs |
| Background resume completes; GET returns `completed` + report in outline order | `tests/test_api.py` | integration | sections reach `verified` (stubs); `version` bumped |
| Invalid body → 422 | `tests/test_api.py` | integration | missing topic, blank/whitespace topic, topic > 500 chars, wrong type |
| GET unknown id → 404 | `tests/test_api.py` | integration | random uuid, non-uuid string |
| Planner fails → 502, nothing registered | `tests/test_api.py` | integration | planner raising `PlannerError` |
| No API key → 503 | `tests/test_api.py` | integration | default real planner with conftest-cleared keys (`ConfigError`) |
| Background failure → GET `failed` + error text, outline kept | `tests/test_api.py` | integration | writer node raising `RuntimeError` |
| Runs are tagged with the returned thread_id | `tests/test_api.py` | integration | node reads `config["metadata"]["thread_id"]` == response thread_id (both phases) |
| Concurrent runs isolated | `tests/test_api.py` | integration | two POSTs → distinct ids, distinct topics in GET |
| Health check | `tests/test_api.py` | integration | `GET /health` → 200 |
| Report integrity at the API boundary | `tests/test_api.py` | integration | report built via `core.models.Report` (unknown source IDs would raise) |

## Auth & Data-Safety Impact
- **No authentication** in this ticket (review D3: accepted by the ticket owner for local dev): anyone who can reach the port can start runs (each costs LLM/search quota) and read any run by id. Thread ids are random uuid4, not enumerable, but this is not access control. README states: keep uvicorn's default `127.0.0.1` bind and do not expose publicly. Follow-up: auth ticket before any deploy.
- **Data:** the topic is held in process memory and, when `LANGSMITH_TRACING=true`, sent to LangSmith (already the case for the planner prompt). No secrets in responses: error text is `Type: message` from our own exceptions; `ConfigError` messages name the env var, never its value.
- **Input bounds:** topic capped at 500 chars to bound token cost.

## Risks
1. **POST blocks on the planner LLM call.**
   - What could go wrong: POST holds a worker thread for the whole planner call, including up to 3 `PlannerError` retries. LLM clients currently have no timeout (`core/llm.py`, known issue from the PR #6 review), so a stalled provider hangs the request.
   - Blast radius: one hung request; threadpool exhaustion under load.
   - Mitigation: sync routes run in the threadpool (40 threads by default); a follow-up ticket adds `LLM_TIMEOUT` to `get_llm`.
   - Detection: LangSmith latency for `module:research` runs; client-side timeouts.
2. **Multi-worker or restart loses runs.**
   - What could go wrong: an in-memory checkpointer is per process. With `--workers > 1`, GET can hit another process and return 404; a restart drops every run in progress.
   - Blast radius: every run in progress.
   - Mitigation: README and a code comment say "single worker"; the checkpointer is injectable for the SQLite follow-up.
   - Detection: 404s for ids that POST just returned.
3. **Background failures go silent.**
   - What could go wrong: Starlette drops background-task exceptions after the response has been sent.
   - Blast radius: a run stuck at `running` forever.
   - Mitigation: `resume()` records `failed` plus the error text and logs it with `logger.exception`, covered by a test.
   - Detection: GET shows `failed`; logs.

## Review record
`/bstack:plan-review eng` on 2026-11-30.

| # | Finding | Type | Outcome |
|---|---|---|---|
| 1 | Log events not named, no thread_id on log lines (§5.1/§5.2) | BLOCKER | Addressed: five named events on `api.runs`, thread_id on each, topic text not logged (Tasks §3, diagram, test table) |
| 2 | `running` status untested (TestClient runs background tasks before returning) | BLOCKER | Addressed: no-op-resume test app asserts `running` + planned sections (test table) |
| 3 | Endpoints unauthenticated | QUESTION | Decided by ticket owner (D3): open for local dev, README localhost warning, auth follow-up ticket before deploy |
| 4 | Citation-integrity failure on GET would 500 | QUESTION | Decided (D4): 200 with `report: null` + `error`, logged `research.integrity_failed` |
| 5 | 201 vs 202 for async start | NICE-TO-HAVE | Accepted (D5): 202 + `Location: /research/{thread_id}` |

Not applicable to this plan: DDD imports (Python repo), migrations/locking (no DB), feature flag (new isolated surface, reverted by PR revert).

## Implementation amendments (from `/bstack:review` of the branch, approved by the ticket owner)

| # | Change | Why |
|---|---|---|
| S1 | Clients get fixed error messages: 502 detail, failed-run `error` (`Run failed (<Type>); details are in the server log.`), `INTEGRITY_ERROR`; details only in logs | Provider/SDK exception text can carry URLs, response bodies or LLM output; endpoints are unauthenticated |
| S2 | `MAX_ACTIVE_RUNS = 8` (planning + running), POST → 429 above it; GET and `/health` are `async` | Each run holds an anyio threadpool thread (default 40); polling must not starve |
| S3 | `build_research_graph` rejects `interrupt_after` without a checkpointer; `ResearchRuns(graph)` rejects a graph that doesn't pause after the planner | Otherwise the run silently stops with nothing to resume |
| S4 | `research.start_failed thread_id=... error_type=...` on 502/503 (type only for PlannerError/ConfigError, traceback for anything else) | §5.1/§5.2: a failed start left only `research.started`; PlannerError messages quote the topic |
| S5 | `start()` reuses `run_research()`; registry entries are a `_Run` dataclass; dead branch and unused `app.state.runs` removed; README/CLAUDE.md drift fixed | Pattern + simplicity review |

Follow-ups (new tickets): run eviction (TTL) + `delete_thread` for failed starts (§9.2); T017 `awaiting_approval` status + compare-and-set before resume; tag the topic as `<topic>…</topic>` in the planner prompt (§8.1); `TrustedHostMiddleware` against DNS rebinding; document `--timeout-graceful-shutdown`; `LLM_TIMEOUT` in `get_llm`.

## PR #15 review changes (requested by Tanishq, rebased on main after T017)

| # | Review point | Change |
|---|---|---|
| 1 | Done-when not met: POST resumed the run immediately, so it never waited for outline approval | POST now returns `awaiting_approval` and nothing runs until `POST /research/{thread_id}/outline` (`OutlineDecision`: approve or edit). That endpoint claims the run (409 if it isn't waiting or is already running) and resumes it as a background task |
| 2 | Duplicated T017 (`interrupt_after`, `invoke(None)`, `InMemorySaver`) | Dropped the `interrupt_after` graph option. The graph is built with `outline_approval=True` on `get_checkpointer()` (SQLite, `CHECKPOINT_DB`) and driven with `start_research` / `submit_outline_decision`. Those two gained an optional `config=` so both phases keep their LangSmith tags |
| 3a | Provider errors returned a bare 500 | SDK/network failures while starting a run (exception from `groq`, `google`, `httpx`, `openai`, `anthropic`, `requests`, or any `OSError`) map to 502 with a fixed message; real bugs stay 500 |
| 3b | `_runs` never evicted | Removed the per-run registry. Status is derived from the checkpoint (interrupt → `awaiting_approval`, nothing left → `completed`, failed task or stopped mid-run → `failed`); the only in-process state is the set of executing thread_ids, which shrinks as runs finish. Checkpoints live in the SQLite file by T017's design |

Effects on earlier decisions: D4 (in-memory) is replaced by T017's SQLite checkpointer, so paused runs survive a restart; a run executing when the server stops shows `failed`. The `MAX_ACTIVE_RUNS` cap now counts executing runs only (paused runs hold no thread). The checkpointer is opened in the app lifespan, so importing `api.main` reads no settings.

Still follow-ups: pruning old checkpoints from the SQLite file; tagging the topic in the planner prompt (§8.1); a Host-header check; `--timeout-graceful-shutdown` docs; `LLM_TIMEOUT`.
