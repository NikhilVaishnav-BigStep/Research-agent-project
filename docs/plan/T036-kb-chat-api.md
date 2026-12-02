# Plan: API for knowledge-base ingest and chat

Ticket: **T036**. Branch: `feat/T036-kb-chat-api`, stacked on `feat/T035-chat-memory` (on `feat/T034-grounded-answers`).

Done when: **`POST /kb/{id}/ingest` puts a report into the knowledge base and `POST /chat/{id}` answers questions about it, keeping a conversation by `session_id`.** Plus: errors in the common format (T022), OpenAPI documents them, offline tests.

## Decisions

1. **`{id}` is the research run's `thread_id`,** also the report's id in Chroma (one collection per report, T033). No separate report registry.
2. **Ingest only completed runs, and only verified sections** (`ResearchRuns.verified_report` uses `compile_report`). A run that is still running, waiting for approval or failed → 409 `RUN_CONFLICT`; a completed run with no verified section → 409 (an empty knowledge base would only ever say "I don't know"). This is stricter than `GET /research/{id}`, whose report may include unverified sections.
3. **Re-ingest is the same call** (T033 replaces the collection). `200` with `report_id`, `sections`, `chunks`, `embeddings`.
4. **Chat:** `{"question", "session_id"?}`; without `session_id` a new uuid is created and returned. Follow-ups are rewritten (T035), answers are grounded or "I don't know" (T034). The response carries `answer` (plain text with citation numbers), `citations` (section + sources per number), `status`, `reason`, `standalone_question`.
5. **Errors in the common format:** `NOT_INGESTED` 409 (chat before ingest), `REINGEST_REQUIRED` 409 (other embeddings model), `SESSION_CONFLICT` 409 (session of another report), `ANSWER_ERROR` 502 (malformed LLM answer), unknown run 404, provider failures 502/503 via `provider_failure` (now shared with `POST /research`). Messages are fixed text.
6. **Tracing:** each chat turn is tagged `module:chatbot`, `thread_id` = session id (LangSmith groups a conversation), topic = the run's topic.
7. **Privacy in logs:** `kb.ingested`, `chat.answered`, `chat.failed` carry ids and counts only; no question or answer text.

## Not done
No cap on concurrent chat requests (they don't count towards `MAX_ACTIVE_RUNS`); no auth (localhost only, like the rest of the API); no GET for a session's history.

## Rollback path
Additive routes and error codes; `start()` now uses the extracted `provider_failure` (same behaviour). Revert the PR.

## Test plan
Ingest: finished run, re-ingest, unknown run 404, unfinished 409, no verified section 409, only verified sections ingested. Chat: answer with citations + follow-up in the same session, off-topic "I don't know" without an LLM call, before ingest 409, unknown run 404, other report's session 409, other embeddings model 409, malformed answer 502, provider network 502 / rate limit 503 + Retry-After, failed turn not kept, 422 bodies, tracing tags, logs without text, OpenAPI error sets. Existing API tests unchanged.
