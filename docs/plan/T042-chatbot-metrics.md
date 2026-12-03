# Plan: Chatbot metrics (RAGAS + "I don't know" accuracy)

Ticket: **T042**. Branch: `feat/T042-chatbot-metrics`.

Done when: **for a report and its test questions, we get faithfulness, answer relevancy, context precision and context recall (RAGAS), plus the correct-refusal and false-refusal rates.**

Brief: Module 4, chatbot quality: faithfulness, answer relevancy, context precision / recall; and whether the bot says "I don't know" when it should.

## Decisions

1. **RAGAS 0.4 classic metrics via `ragas.evaluate`** (`Faithfulness`, `ResponseRelevancy`, `LLMContextPrecisionWithReference`, `LLMContextRecall`). `evaluate` accepts our LangChain chat model and embeddings directly, so the judge stays swappable through `get_llm()` / `get_embeddings()`. The newer "collections" metrics need RAGAS's own OpenAI-style client, so they are not used.
2. **Reference answers come from the report.** The test set has questions, not answers, and a given report may not cover every "answerable" question. An LLM judge reads the report (clipped, see 10) and writes the answer it supports, or says it isn't covered. That reference drives context precision/recall, and decides whether a refusal was right.
3. **"I don't know" accuracy:** should decline = unanswerable questions + answerable ones this report doesn't cover; should answer = the rest. `correct_refusal_rate` = declined / should decline; `false_refusal_rate` = declined / should answer. Each lists its failing questions.
4. **RAGAS scores apply where they mean something:** faithfulness and answer relevancy only for answers given (a declined question's miss is in the false-refusal rate); context precision/recall for every question the bot should answer, and 0 without a RAGAS call when nothing was retrieved. RAGAS NaNs (unparseable judge output, timeouts) are left out of the means and counted as `failed`. Provider errors are not NaN: RAGAS would swallow them (`raise_exceptions=False`), so an `on_llm_error` callback (LLM) and `SymmetricEmbeddings` (embeddings, which fire no callbacks) record them and, if a score came back missing, the first is raised once `evaluate` returns (an error a retry recovered from costs nothing). RAGAS's own retries are off: the LLM SDKs already retry, and two layers would multiply attempts.
5. **Independent questions.** Each question goes straight to `answer_question` (no chat history), so one question's result doesn't depend on another's.
6. **Separate judge allowed** (`judge_llm`), so the chatbot's model doesn't have to grade itself.
7. **No phoning home:** RAGAS sends anonymous usage events unless `RAGAS_DO_NOT_TRACK` is true; it is set (`setdefault`) before RAGAS runs.
8. `Answer.contexts` now carries each retrieved chunk's text without `[S#]` markers (RAGAS judges against it). Chat history doesn't store it.
9. **Failures stay per question:** a malformed reference or answer marks that question `error` (left out of the scores, listed in `errors`) and the run goes on; provider errors propagate.
10. **Bounded judge input:** the reference judge gets the report clipped per section and in total, so one call fits free-tier limits. A question the judge doesn't find in a clipped report (a section shortened or left out) is an error (unknown), not "not in this report", since the left-out sections might hold it.
11. **Symmetric embeddings for RAGAS:** answer relevancy compares `embed_query(question)` with `embed_documents(generated questions)`; bge's query instruction would skew it low, so RAGAS gets a wrapper that embeds queries like documents.

## New dependency
`ragas` (0.4.4), in the optional dependency group `eval` (`uv sync --group eval`; pip: `requirements-eval.txt`), not the main dependencies. It is large (pulls `openai`, `langchain-openai`, `datasets`, `sqlalchemy`, ...) and pulls `scikit-network`, which has wheels only up to CPython 3.13: on 3.14/3.15 it builds from source and needs a C toolchain, which would make the whole app uninstallable for a module only `eval/` uses. Imported lazily only in `eval/chatbot_metrics.py`.

## Rollback path
Additive (new module, prompt, dependency; one optional field on `Context`). Revert the PR.

## Test plan
Reference judge (covered, not covered, blank, malformed, escaping); `run_cases` (references only for answerable questions, citation numbers stripped, contexts kept, separate judge); refusal rates incl. "not in this report" and empty groups; RAGAS routing (which samples get which metrics, nothing retrieved → 0 without a call), NaN → None + failed count, means; the real `ragas.evaluate` offline with a fake chat model (no crash, NaN → failed, no analytics request); end to end through Chroma with fake embeddings.
