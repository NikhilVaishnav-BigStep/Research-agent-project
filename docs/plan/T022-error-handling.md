# Plan: Error handling & rate-limit backoff

Ticket: **T022**. Branch: `feat/T022-error-handling`.

Done when: **the API answers every error in one common format, and 429s from the LLM and search providers are retried with exponential backoff.** Plus the defaults: offline tests, `uv run pytest` green, new settings in `.env.example` + README.

## What exists today

| Where | 429 handling before T022 |
|---|---|
| Groq (`groq` SDK 1.7) | Retries 408/409/429/5xx with exponential backoff + jitter (0.5 s → 8 s) and honours `Retry-After`, but only `max_retries=2` (hard-coded default) |
| Gemini (`google-genai` 3.6 via `langchain-google-genai` 4.5) | Retries 408/429/5xx with exponential backoff (1 s → 60 s, tenacity); `max_retries=6` means 6 *attempts* (5 retries), and 0 silently means the default 5 |
| Tavily | `UsageLimitExceededError` on 429 → `SearchProviderError` → immediate fallback to ddgs, no retry |
| ddgs | Rotates engines internally; `RatelimitException` exists but 9.x never raises it |
| API | Errors are `{"detail": "..."}`, but 422 is FastAPI's list-of-dicts and 500 is plain text. A Gemini error during `POST /research` was a 500 (its exception lives in `langchain_google_genai`, not `google`) |

## Decisions

1. **LLM backoff stays in the SDKs, configured from one setting.** Both SDKs already do exponential backoff with jitter and honour `Retry-After`. Wrapping the model in our own retry would multiply attempts (ours × theirs), and `Runnable.with_retry()` returns a runnable without `with_structured_output`. So `LLM_MAX_RETRIES` (default 5, 0–10) is passed by `get_llm()` to every provider, in the same meaning (retries after the first call); the Gemini builder converts it to attempts (`n + 1`). Both mappings are pinned by tests against an `httpx.MockTransport` (Groq through `http_client`, Gemini through `client_args`), so an SDK upgrade that changes the meaning fails CI.
2. **Search backoff lives in `FallbackSearch`.** Adapters raise `SearchRateLimitError` (a `SearchProviderError`) for a 429. The chain retries the *same* provider up to `SEARCH_MAX_RETRIES` (default 2) with exponential backoff (1 s base, 8 s cap, equal jitter), each attempt with its own `SEARCH_TIMEOUT` deadline, then falls back to the next provider. Other provider errors still fall back immediately. If the provider's `Retry-After` is longer than the cap, it is not retried at all (an 8 s wait would only earn another 429); it falls back at once. (Tavily and ddgs don't expose `Retry-After` today, so this matters for future providers.)
3. **`core/retry.py` holds the shared pieces:** `backoff_delay()`, `call_with_backoff()`, `is_rate_limit_error()` (LangChain's `ModelRateLimitError`, `status_code`/`code == 429` anywhere in the cause chain) and `retry_after_seconds()`. Future providers (embeddings, vector stores) reuse them.
4. **One API error body:** `{"error": {"code": "...", "message": "...", "fields": [...]}}` (`fields` only on 422). Codes: `VALIDATION_ERROR` 422, `NOT_FOUND` 404, `METHOD_NOT_ALLOWED` 405, `RUN_CONFLICT` 409, `TOO_MANY_RUNS` 429, `PLANNER_ERROR` 502, `PROVIDER_ERROR` 502, `PROVIDER_RATE_LIMITED` 503 (+ `Retry-After`), `CONFIG_ERROR` 503, `INTERNAL_ERROR` 500, `HTTP_ERROR` for any other framework HTTP error. Messages stay fixed; 422 `fields` carry pydantic's `loc` + `msg` but not its `input` (request-body validators must not quote the value). Each route documents only the statuses it can return.
5. **Run errors use the same shape:** `RunResponse.error` becomes `{code, message}` with `RUN_FAILED`, `RUN_STOPPED`, `INTEGRITY_FAILED`. A failed run can't say *why* it failed: LangGraph stores a task's error as a string repr in the checkpoint, so its type is gone. Details stay in the server log.
6. **Upstream rate limit while starting a run → 503 `PROVIDER_RATE_LIMITED`,** not 429: the client did nothing wrong. `Retry-After` is the provider's value when it gave one, else 60 s (free-tier limits are per minute).
7. **Fix:** `is_provider_error` also matches LangChain's `ModelError` and `langchain_google_genai` errors, so Gemini failures are 502, not 500.
8. **A provider 401/403 is 503 `PROVIDER_AUTH_FAILED`,** not 502 "try again later": retrying can't fix it. It has its own code rather than `CONFIG_ERROR` (missing setting) so clients can tell the two apart without parsing the message, and its message says "key or account access", since a 403 can also mean the API isn't enabled, a region restriction or billing.
9. **Scope: provider errors are classified only while a run starts** (`POST /research`, the planner, inside the request). Search, writer and verify run in a background task after approval; a provider failure there (including a 429 that outlasts the SDK backoff) ends the run as `RUN_FAILED`, because the checkpoint keeps only a string repr of the error.

## Follow-ups (not in this PR)
- **Mid-run rate limits:** record the failure kind on the run (e.g. a `RUN_RATE_LIMITED` code) so clients polling `GET /research/{id}` can tell "retry later" from "broken". Needs the cause stored by us, not read back from LangGraph's error repr.
- **`POST /research` latency:** the planner runs inside the request, and with `LLM_MAX_RETRIES=5` a rate-limited start can hold a threadpool thread for tens of seconds. Options: a lower retry count for the planner, a per-start time budget, or an asynchronous start (202 before planning).
- **Writer/verify under rate limits:** each section's LLM call now sits behind up to 5 SDK retries; tune `LLM_MAX_RETRIES` and the writer's `MAX_WORKERS` together.

## Rollback path
All additive except the API error body (`detail` → `error`), which has no consumers yet (`ui/` is empty). Revert the PR.

## Test plan
- `core/retry.py`: delay growth, cap, jitter bounds, `Retry-After` honoured and capped, retry count, non-rate-limit errors not retried, cause-chain detection (Groq `RateLimitError`, `ModelRateLimitError`, wrapped errors).
- `get_llm`: `LLM_MAX_RETRIES` reaches Groq (`max_retries`) and Gemini (attempts `n + 1`); explicit `max_retries=` still wins. A real `ChatGroq` against an `httpx.MockTransport` answering 429, 429, 200 succeeds after 2 backoffs (sleep patched).
- Search: Tavily 429 → `SearchRateLimitError`; the chain retries with growing delays then succeeds; retries exhausted → falls back to ddgs; other errors don't retry; setting wired by `get_search_provider`.
- API: every error status returns the common body (422 with `fields`, 404 unknown run and unknown route, 405, 409, 429, 502 × 2, 503 × 3 incl. `Retry-After` and a rejected key, 500 with `raise_server_exceptions=False`, since Starlette re-raises after the 500 response); per-route OpenAPI error sets; `RunResponse.error` codes.
- `core/retry.py`: `Retry-After` over the cap gives up at once (also through `FallbackSearch`: falls back with no wait); `is_auth_error` for 401/403.
- Gemini: a real `ChatGoogleGenerativeAI` against an `httpx.MockTransport` answering 429, 429, 200 succeeds; `max_retries` 0 and 2 make exactly 1 and 3 calls.

## Also fixed on the way
- `is_rate_limit_error` follows `raise ... from` (`__cause__`) only, so a bug raised while handling a 429 stays a 500.
