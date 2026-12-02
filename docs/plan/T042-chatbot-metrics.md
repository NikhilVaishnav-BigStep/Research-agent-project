# Plan: Chatbot metrics (RAGAS + "I don't know" accuracy)

Ticket: **T042**. Branch: `feat/T042-chatbot-metrics`.

Done when: **for a report and its test questions, we get faithfulness, answer relevancy, context precision and context recall (RAGAS), plus the correct-refusal and false-refusal rates.**

Brief: Module 4, chatbot quality: faithfulness, answer relevancy, context precision / recall; and whether the bot says "I don't know" when it should.

## Decisions

1. **RAGAS 0.4 classic metrics via `ragas.evaluate`** (`Faithfulness`, `ResponseRelevancy`, `LLMContextPrecisionWithReference`, `LLMContextRecall`). `evaluate` accepts our LangChain chat model and embeddings directly, so the judge stays swappable through `get_llm()` / `get_embeddings()`. The newer "collections" metrics need RAGAS's own OpenAI-style client, so they are not used.
2. **Reference answers come from the report.** The test set has questions, not answers, and a given report may not cover every "answerable" question. An LLM judge reads the whole report and writes the answer it supports, or says it isn't covered. That reference drives context precision/recall, and decides whether a refusal was right.
3. **"I don't know" accuracy:** should decline = unanswerable questions + answerable ones this report doesn't cover; should answer = the rest. `correct_refusal_rate` = declined / should decline; `false_refusal_rate` = declined / should answer. Each lists its failing questions.
4. **RAGAS scores apply where they mean something:** faithfulness and answer relevancy only for answers given (a declined question's miss is in the false-refusal rate); context precision/recall for every question the bot should answer, and 0 without a RAGAS call when nothing was retrieved. RAGAS NaNs are left out of the means and counted as `failed`.
5. **Independent questions.** Each question goes straight to `answer_question` (no chat history), so one question's result doesn't depend on another's.
6. **Separate judge allowed** (`judge_llm`), so the chatbot's model doesn't have to grade itself.
7. **No phoning home:** RAGAS sends anonymous usage events unless `RAGAS_DO_NOT_TRACK` is true; it is set (`setdefault`) before RAGAS runs.
8. `Answer.contexts` now carries each retrieved chunk's text (RAGAS judges against it).

## New dependency
`ragas` (0.4.4). Large (pulls `openai`, `langchain-openai`, `datasets`, `sqlalchemy`, ...), imported lazily only in `eval/chatbot_metrics.py`. Installs on Python 3.15.

## Rollback path
Additive (new module, prompt, dependency; one optional field on `Context`). Revert the PR.

## Test plan
Reference judge (covered, not covered, blank, malformed, escaping); `run_cases` (references only for answerable questions, citation numbers stripped, contexts kept, separate judge); refusal rates incl. "not in this report" and empty groups; RAGAS routing (which samples get which metrics, nothing retrieved → 0 without a call), NaN → None + failed count, means; the real `ragas.evaluate` offline with a fake chat model (no crash, NaN → failed, no analytics request); end to end through Chroma with fake embeddings.
