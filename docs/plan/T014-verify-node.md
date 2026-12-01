# T014: Verify node (check cited sources support the claims)

**Ticket:** T014. Verify node. Replaces `stubs.verify`.
**Done when (confirmed default):** an LLM checks each claim against the text of the
sources it cites; unsupported citations are removed and claims left with no support
are dropped (no citation, no claim); the section is marked `VERIFIED`; every drop is
logged to `errors`; per-claim verdicts are kept for the eval harness.
**Depends on:** T011 (`core.citations` to rewrite claim markers; `compile_report`).
**Branch:** `feat/T014-verify-node`, stacked on `feat/T011-citations-report`.

## Design

* `agents/research/verify.py`: `make_verify_node(llm=None)`, `verify` (default node).
  For each `DRAFTED` section:
  1. Citations of IDs missing from `state["sources"]`, or of sources with no text,
     are unsupported without an LLM call (brief: "check that cited sources actually exist").
  2. One structured-output call per section (`get_llm(temperature=0)`,
     `prompts/verify.md`): claims (markers stripped, cited IDs as an attribute) +
     the cited passages, tagged and escaped like the writer's prompt (shared
     helpers moved to `agents/research/prompting.py`). The model returns a verdict
     per (claim, cited source) and a per-claim `fully_supported` + `unsupported_parts`.
  3. Unsupported citations are removed from `source_ids` and the inline markers
     (`core.citations.rewrite_citations`); a claim with no supporting source is dropped.
  4. Section → `VERIFIED`; if nothing survived → back to `PLANNED` with no claims
     (writer redrafts it next run; `compile_report` skips it).
* Kept-but-partly-unsupported claims stay (a supporting source backs part of
  them), and are logged and counted by `groundedness()`.
* Missing verdict for a checked pair / malformed answer / provider error → section
  stays `DRAFTED` and is retried next run; all LLM calls failing → raise. Bugs propagate.
* `version` +1 only when claims changed or were dropped; status-only otherwise.

### State

`verification: dict[section_id, SectionVerification]` (merged by ID; reset with
`Overwrite({})` by planner/approval on replan; models added to `CHECKPOINT_TYPES`).
`SectionVerification.claims[i]` = `ClaimVerification(text, checks=[CitationCheck(source_id,
supported, reason)], fully_supported, unsupported_parts, kept)`.
`groundedness(verification)` = fully supported claims / checked claims (brief §5 metric).

## Tests

`tests/test_verify_node.py` (fake LLM, offline): pass-through without version bump,
citation removal from IDs + text, claim drop, section reset to `PLANNED`, partial
support kept + logged, missing/unreadable sources not sent to the LLM, prompt
escaping, missing/conflicting verdicts, provider errors, bug propagation,
`ConfigError`, end-to-end graph + Markdown, checkpoint round-trip. LLM-free graph
tests now stub verify alongside the writer.

## Possible follow-up

Drop (or ask the writer to rewrite) claims that are not `fully_supported` instead of
keeping them. Compare both in the eval harness (brief: with/without verification).
