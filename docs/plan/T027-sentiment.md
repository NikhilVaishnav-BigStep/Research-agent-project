# T027: Sentiment: per-section (LLM) + overall

**Ticket:** T027. Positive / neutral / negative with a short justification per section, then an overall label.
**Done when (confirmed default):** one LLM call per report section returns a label and
a short non-empty justification; a final step gives the overall label with a
justification; labels are validated; failures are logged and the section skipped; the
run raises if every section fails; tests use a fake LLM.
**Depends on:** T026 (analysis graph and `AnalysisState`).
**Branch:** `feat/T027-sentiment`, stacked on `feat/T026-analysis-graph`.

## Decisions

* Overall label: one more LLM call over each section's title, label and
  justification (confirmed), so central sections can weigh more than a majority vote.
* LLM-based rather than a HuggingFace classifier (brief allows either): the
  justification is required, and section text is long, domain-specific prose.

## Design (`agents/analysis/sentiment.py`, default `sentiment` node)

* Sections to analyse: written sections (with claims) not yet in
  `section_sentiments`, or whose stored `text_hash` differs from
  `section_hash(section)` (sha256 of title + plain text, in `state.py`), so an edited
  section is re-analysed on the same thread (PR #26 review). Entries for sections no
  longer written are deleted (`None` through `merge_by_id`), as is the old entry of an
  edited section whose re-analysis fails. Sections run in parallel on a `ContextThreadPoolExecutor` (calls stay in
  the LangSmith trace), `get_llm(temperature=0)`, structured output
  `SentimentVerdict(label: Literal[...], justification)`.
* Prompt input: topic, section title and the claims as plain text (citation markers
  stripped), tagged and escaped with the research prompt helpers
  (`prompts/sentiment_section.md`). Overall prompt: `<section title label>justification`
  rows in report order (`prompts/sentiment_overall.md`).
* Justifications: one line, capped at 400 chars; a blank one counts as malformed.
* Overall is computed only when every written section has a sentiment, so it never
  describes part of the report; otherwise it waits (logged) and a re-run retries only
  the missing sections, then the overall. It is recomputed whenever a section was
  re-analysed or removed; if it can't be yet, a stale overall is set to None.
* Failures: malformed or provider error per section → logged `[<id>] ...`, skipped;
  every section failing → raise; overall failure → logged, retried next run; bugs
  propagate; `ConfigError` before any call.

## Tests

`tests/test_sentiment_node.py`: labels + overall (overall last), overall prompt order,
escaping and marker stripping, justification cleanup, empty sections ignored,
malformed / invalid label / provider error per section, partial re-run, no-op when
done, overall-only retry, edited section re-analysed (unchanged ones not re-asked,
hash-less entries re-analysed), removed section deleted, stale overall cleared,
same-thread checkpointed repro of the review (edit and removal), overall failure, all-fail raise, bugs, `ConfigError`, graph
end to end, trace propagation (fails with a plain thread pool).
