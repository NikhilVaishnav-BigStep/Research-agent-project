# Plan: Grounded answers with citations + "I don't know"

Ticket: **T034**. Branch: `feat/T034-grounded-answers` (stacked: T035 and T036 build on it).

Done when: **an answer uses only retrieved chunks, cites the section and source of what it says, and is "I don't know" when nothing relevant was retrieved.** Plus the defaults: offline tests, `uv run pytest` green.

Brief: Module 3, "answers must be grounded in the report and show which source/section they came from; if the answer is not in the knowledge base, say so instead of making something up."

## Decisions

1. **Refuse before the LLM.** If no chunk clears `RETRIEVER_MIN_SCORE` (T033), the answer is "I don't know" and no LLM call is made: cheap, and the model can't be tempted to answer from its own knowledge.
2. **Cite passages, not source ids.** Retrieved chunks are shown as `<passage id="C1" section="...">` and the answer cites `[C#]`. A passage maps to exactly one section and to the sources its claims cite, so "section + source" is unambiguous. The claims' `[S#]` markers are stripped from the passages so the model has one id scheme to copy.
3. **No citation, no claim, enforced in code.** Every answer paragraph must cite a retrieved passage; uncited paragraphs, paragraphs with a URL, and encoded markup are dropped (same checks as the writer). The model can also say `found=false`. Either way an answer with nothing grounded left is "I don't know", with a `reason` (`no_relevant_chunks`, `not_in_passages`, `no_cited_paragraph`).
4. **Citations come from our data.** Numbers are renumbered `[1]`, `[2]` by first use; each `Citation` is built from the retrieved chunk's metadata (section id/title, source ids/URLs), so the model can't invent a source.
5. **Untrusted input is escaped.** The question (user) and the passages (LLM-written report text from web pages) are tagged and escaped with the research prompt helpers.
6. **Standalone questions only.** Follow-ups are rewritten into standalone questions by T035 before reaching `answer_question`; this step has no chat history.
7. **For evaluation**, `Answer.contexts` records the retrieved chunks and scores (context precision/recall in the eval harness).

## Rollback path
Additive (new `kb/answer.py`, `prompts/answer.md`; the writer's URL regex is now public as `URL_PATTERN`). Revert the PR.

## Test plan
Citations map to section + sources and are renumbered by first use; nothing retrieved → "I don't know" with no LLM call; `found=false` → "I don't know"; uncited / unknown-id / source-id / URL / encoded paragraphs dropped; mixed answers keep only cited paragraphs; malformed output → `AnswerError`; provider errors propagate; prompt escapes question and passages and strips `[S#]`; end to end through Chroma with fake embeddings (on-topic, off-topic, unknown report).
