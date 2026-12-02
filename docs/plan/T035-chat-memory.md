# Plan: Conversation memory & follow-up rewriting

Ticket: **T035**. Branch: `feat/T035-chat-memory`, stacked on `feat/T034-grounded-answers`.

Done when: **chat history is kept per session, and a follow-up question is rewritten into a standalone question before it is searched and answered.** Plus the defaults: offline tests, `uv run pytest` green, new settings in `.env.example` + README.

Brief: Module 3, "the chatbot should handle follow-up questions (conversation memory)".

## Decisions

1. **Rewrite, then retrieve.** Retrieval embeds one question; "And in 2024?" alone finds nothing. The follow-up is rewritten into a standalone question from the recent turns, and that is what T034 searches and answers. The answer step itself stays history-free, so grounding rules don't change.
2. **No rewrite on the first turn,** and none with `CHAT_HISTORY_TURNS=0`: no extra LLM call when there is nothing to resolve.
3. **History shown to the rewriter** = the last `CHAT_HISTORY_TURNS` (default 4) turns' standalone questions and answers, citation numbers removed, each clipped to 600 characters, tagged and escaped (user input and model output). Bounded prompt size on free-tier limits.
4. **A failed rewrite doesn't fail the turn:** a malformed or blank rewrite falls back to the original question (logged). Provider errors still propagate (the API maps them).
5. **Sessions in SQLite (`CHAT_DB`)**, like the checkpoints and the cache: history survives an API restart; no new dependency. One connection with a lock (single API worker).
6. **A session belongs to one report.** Its first turn binds it; using it with another report is refused (`SessionConflictError`), so one report's conversation can't leak into another's rewrites.
7. **Store only answered turns:** a turn is written after the answer comes back (including "I don't know"), so an error leaves no half turn.

## Not done
No session expiry or listing endpoint (sessions are small; `ChatSessions.delete` exists). No history in the answer prompt itself.

## Rollback path
Additive (new `kb/chat.py`, `kb/sessions.py`, `prompts/rewrite_question.md`, two settings). Revert the PR.

## Test plan
Sessions: order, history window, separate sessions, binding to a report, reopen from disk, delete, concurrent appends, `:memory:`, settings bounds. Chat: first turn not rewritten; follow-up rewritten and answered as the standalone question; malformed/blank rewrite falls back; provider error propagates; prompt escapes and clips history and drops citation numbers; history window follows the setting; zero turns never rewrites; another report's session refused; failed turn stores nothing; "I don't know" turns remembered; default LLM created only when needed.
