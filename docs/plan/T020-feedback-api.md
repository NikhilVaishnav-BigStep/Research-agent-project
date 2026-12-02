# Plan: API for outline edits and feedback

Ticket: **T020**. Branch: `feat/T020-feedback-api`, stacked on `feat/T018-feedback-router` (PR #39).

Done when: **`POST /research/{id}/outline` resumes the run with an edited outline, and `POST /research/{id}/feedback` applies a change request and returns the updated report.**

## Decisions

1. **`/outline` already does this** (T012/T017): `{"decision": "edit", "sections": [...]}` resumes the run with the edited outline (`tests/test_api.py::test_edit_replaces_the_outline`). On T018's graph, which now starts at a router, it still passes; a new test also edits the outline and then sends feedback.
2. **`/feedback` is synchronous and returns the updated run.** The ticket asks for the updated report in the response, and only the target sections are re-researched, so the wait is one section's search/read/write/verify. The body is `{"instruction", "section_id"?}`; the response is `{"thread_id", "change", "run"}` where `change` is T018's `ChangeRequest` and `run` is the same `RunResponse` as `GET /research/{id}`.
3. **Only a completed, idle run takes feedback:** waiting for its outline, running or failed → 409 `RUN_CONFLICT`; the check and the claim on the run happen under one lock, so two concurrent requests can't both run; feedback counts towards `MAX_ACTIVE_RUNS` (429).
4. **A failed update rolls back.** T018 leaves a run that failed mid-update resumable (`graph.invoke(None)`), but the API has no resume call, and the run would show as `failed` and refuse all further feedback. So on any failure the thread is forked back to the finished checkpoint it had before (`graph.update_state(snapshot.config, None)`): the run stays `completed` with its previous report and the client can send the same request again. Provider failures then map to 502/503 through `provider_failure` (the same helper as on the T036 branch, added identically so the two stacks merge cleanly).
5. **Traced like the run:** `run_config("research", topic, thread_id)`, so the update shows in the run's LangSmith thread. Logs carry ids and counts, never the instruction.

## Rollback path
Additive route; `start()` uses the extracted `provider_failure` (same behaviour). Revert the PR.

## Test plan
Applied change returns the updated report with only the target changed and `version` +1, and GET agrees; `section_id` fixes the target; unsupported request changes nothing; two requests in a row; outline edit then feedback; 404 unknown; 409 awaiting approval / failed / already running; 429 over the cap; 422 bodies; provider error → 502, run still completed with its old report, retry applies; router rate limit → 503 + Retry-After, rolled back; bug → 500, rolled back; tracing config; logs without the instruction; OpenAPI error set.
