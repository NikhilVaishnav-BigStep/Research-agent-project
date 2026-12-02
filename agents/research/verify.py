"""Verify node: check every drafted claim against the sources it cites (T014).

Brief step 6, "Verify: check that cited sources actually exist and support the
claims". For every `DRAFTED` section the node:

1. Marks citations of sources that don't exist in `state["sources"]`, or have no
   text to check against, as unsupported, without asking the LLM.
2. Sends the remaining claims (markers stripped, cited IDs given as an attribute)
   and the text of the cited sources to the LLM (`core.llm.get_llm(temperature=0)`,
   system prompt `prompts/verify.md`) in one call per section. For every
   (claim, cited source) pair the LLM says whether that source supports the claim
   and why, and for every claim whether it is fully supported and why.
3. Labels each claim (`ClaimVerification.label`, always with a non-empty `reason`):
   `supported` (every statement backed), `partially_supported` (a cited source backs
   part of it) or `unsupported` (nothing backs it). Only `supported` claims are kept,
   with unsupported citations removed from `source_ids` and from the inline markers
   (`core.citations.rewrite_citations`). Anything else is **dropped**: a partly
   supported paragraph would otherwise ship its unsupported sentence uncited.
4. Marks the section `VERIFIED`. If every claim was dropped, the section has nothing
   citable: it goes back to `PLANNED` with no claims, so the writer drafts it again
   on the next run, and `compile_report` leaves it out meanwhile.

Every removed citation and dropped claim is logged to `errors` as
`[<section id>] ...`. The full verdicts are stored in
`state["verification"][section_id]` (`SectionVerification`) for the eval harness
(citation validity, groundedness) and to show the user why something was removed.

`version` is bumped when any claim was changed or dropped (report content). A
section whose claims all pass unchanged only changes status, so it is not bumped.

Failures: a malformed LLM answer (including a missing verdict for a cited source)
or a provider error for one section is logged and leaves that section `DRAFTED`,
so the next run retries it; `compile_report` only shows `VERIFIED` sections, so an
unchecked section never reaches the report. If every section that needed the LLM
failed (malformed or provider error), the first error is raised, but only on a run's
first verify pass (no verify-loop rewrite yet, T015): after that the report already has
verified sections, and the rewrite gate restores a rewritten section whose re-check
failed (agents/research/rewrite.py).

Verify loop (T015): a section rewritten by the writer keeps the claims verify kept
before (`RewriteRequest.kept`) in front of the corrected ones. Those are not judged
again; only the corrected claims are, and their verdicts (with `attempt` = the rewrite
round) are appended to the section's earlier verdicts in `state["verification"]`.
Change flows (T019): during an add-subtopic / expand change, a target's claims from
before the change (`ChangeRequest.base_claims`) are trusted the same way. Programming errors
always propagate. `ConfigError` is raised before any call.

Sections are checked in parallel on a `ContextThreadPoolExecutor`, so the LLM calls
inherit the run's config/callbacks and show up under the verify node in LangSmith.
"""

import logging
from collections.abc import Mapping, Sequence
from functools import lru_cache
from typing import Any

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables.config import ContextThreadPoolExecutor
from pydantic import BaseModel, Field, ValidationError

from agents.research import change_flows
from agents.research.prompting import escape_attr, escape_text, one_line
from agents.research.state import (
    CitationCheck,
    ClaimVerification,
    ErrorRecord,
    ResearchState,
    RewriteRequest,
    SectionVerification,
    VerdictLabel,
)
from core.citations import rewrite_citations, strip_citations
from core.config import PROJECT_ROOT
from core.models import Claim, Section, SectionStatus, Source

logger = logging.getLogger(__name__)

NODE_NAME = "verify"
PROMPT_PATH = PROJECT_ROOT / "prompts" / "verify.md"
MAX_WORKERS = 2  # sections verified in parallel; kept low for free-tier rate limits
# Same as the writer: exceptions that mean a bug in our code, never a failed LLM call.
_BUG_TYPES = (AttributeError, TypeError, NameError, LookupError, AssertionError, ImportError)
_CALL_FAILED = "LLM call failed"
_MALFORMED = "LLM returned"
_MAX_EXCERPT = 80
_NOTHING_CHECKABLE = "no cited source exists or has readable text"


# --- what the LLM fills in ---------------------------------------------------------


class SourceVerdict(BaseModel):
    """Whether one cited passage supports the claim."""

    source_id: str = Field(description="Id of the cited passage, exactly as given.")
    supported: bool = Field(description="True if the passage states or directly implies a fact of the claim.")
    reason: str = Field(description="One short sentence: what the passage says, or what is missing.")


class ClaimVerdict(BaseModel):
    """Verdicts for one claim."""

    claim_number: int = Field(description="Number of the claim as given (1-based).")
    sources: list[SourceVerdict] = Field(description="One verdict per cited passage.")
    fully_supported: bool = Field(description="True if every statement in the claim is backed by a passage.")
    unsupported_parts: list[str] = Field(
        default_factory=list, description="Statements no cited passage backs, as short phrases."
    )
    reason: str = Field(default="", description="One sentence explaining the verdict for the whole claim.")


class VerifyJudgement(BaseModel):
    """Verdicts for every claim of the section."""

    claims: list[ClaimVerdict]


class VerifyError(Exception):
    """The LLM did not return usable verdicts for a section."""


# --- prompt --------------------------------------------------------------------------


@lru_cache
def load_system_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").strip()


def build_prompt(
    topic: str,
    section: Section,
    claims: Sequence[tuple[int, Claim, list[str]]],
    sources: Sequence[Source],
) -> str:
    """User message: the claims to check (number, text without markers, cited IDs) and
    the cited passages, tagged and escaped like the writer's prompt."""
    claim_lines = "\n".join(
        f'<claim number="{n}" cites="{escape_attr(", ".join(ids))}">'
        f"{escape_text(one_line(strip_citations(claim.text, claim.source_ids)))}</claim>"
        for n, claim, ids in claims
    )
    source_blocks = "\n".join(
        f'<source id="{escape_attr(s.id)}" title="{escape_attr(s.title)}">\n'
        f"{escape_text(s.content.strip())}\n</source>"
        for s in sources
    )
    return (
        f"<topic>{escape_text(one_line(topic))}</topic>\n\n"
        f"<section>{escape_text(one_line(section.title))}</section>\n\n"
        f"<claims>\n{claim_lines}\n</claims>\n\n"
        f"<sources>\n{source_blocks}\n</sources>"
    )


def _judge(llm: BaseChatModel, prompt: str) -> VerifyJudgement:
    messages = [SystemMessage(load_system_prompt()), HumanMessage(prompt)]
    try:
        result = llm.with_structured_output(VerifyJudgement).invoke(messages)
        if result is None:  # tool-calling parsers return None when the model answers in prose
            raise VerifyError(f"{_MALFORMED} no structured verdicts")
        return result if isinstance(result, VerifyJudgement) else VerifyJudgement.model_validate(result)
    except (ValidationError, OutputParserException) as exc:
        raise VerifyError(f"{_MALFORMED} malformed verdicts: {exc}") from exc


# --- one section -------------------------------------------------------------------------


def _checkable(source: Source | None) -> bool:
    return source is not None and bool(source.content.strip())


def _excerpt(text: str) -> str:
    text = one_line(strip_citations(text))
    return text if len(text) <= _MAX_EXCERPT else text[: _MAX_EXCERPT - 3].rstrip() + "..."


def _collect(judgement: VerifyJudgement, asked: Sequence[tuple[int, Claim, list[str]]]):
    """Index the verdicts and require one for every (claim, checked source) pair.

    If the LLM returns two verdicts for the same pair, "unsupported" wins."""
    by_pair: dict[tuple[int, str], SourceVerdict] = {}
    by_claim: dict[int, ClaimVerdict] = {}
    for claim_verdict in judgement.claims:
        by_claim.setdefault(claim_verdict.claim_number, claim_verdict)
        for v in claim_verdict.sources:
            key = (claim_verdict.claim_number, v.source_id.strip())
            if key not in by_pair or not v.supported:
                by_pair[key] = v
    missing = [f"claim {n} / {sid}" for n, _, ids in asked for sid in ids if (n, sid) not in by_pair]
    if missing:
        raise VerifyError(f"{_MALFORMED} no verdict for {', '.join(missing)}")
    return by_pair, by_claim


def _label(
    checks: Sequence[CitationCheck], verdict: ClaimVerdict | None
) -> tuple[VerdictLabel, str, list[str]]:
    """The claim's label, a non-empty reason, and its unsupported parts."""
    supported = [c for c in checks if c.supported]
    parts = [one_line(p) for p in (verdict.unsupported_parts if verdict else []) if p.strip()]
    llm_reason = one_line(verdict.reason) if verdict else ""
    if not supported:
        checked = [f"{c.source_id}: {c.reason}" for c in checks if c.reason]
        return "unsupported", llm_reason or "; ".join(checked) or _NOTHING_CHECKABLE, parts
    if verdict is not None and verdict.fully_supported and not parts:
        backed = ", ".join(c.source_id for c in supported)
        return "supported", llm_reason or f"every statement is backed by {backed}", []
    detail = "; ".join(parts) if parts else "not every statement is backed by a cited source"
    return "partially_supported", llm_reason or f"unsupported: {detail}", parts


def verify_section(
    llm: BaseChatModel | None,
    topic: str,
    section: Section,
    sources: Mapping[str, Source],
    *,
    trusted: int = 0,
    attempt: int = 0,
) -> tuple[Section, SectionVerification, list[ErrorRecord]]:
    """Verify one drafted section: the updated section, its verdicts and log entries.

    `llm` may be None only if no claim cites a checkable source. The first `trusted`
    claims were already verified (a verify-loop rewrite keeps them in front of the
    corrected ones, T015): they are kept as they are and not judged again, so the
    returned verdicts cover only the other claims. `attempt` is stored on each verdict
    (0 = first draft, n = n-th rewrite).

    Raises:
        VerifyError: The LLM answer was malformed or missed a verdict.
        Provider errors propagate.
    """
    errors: list[ErrorRecord] = []

    def log(message: str) -> None:
        errors.append(ErrorRecord(node=NODE_NAME, message=f"[{section.id}] {message}"))

    numbered = list(enumerate(section.claims, start=1))[trusted:]
    asked = [
        (n, claim, [sid for sid in claim.source_ids if _checkable(sources.get(sid))])
        for n, claim in numbered
    ]
    asked = [item for item in asked if item[2]]

    by_pair: dict[tuple[int, str], SourceVerdict] = {}
    by_claim: dict[int, ClaimVerdict] = {}
    if asked:
        if llm is None:
            raise ValueError("an LLM is needed to verify claims with checkable sources")
        cited = dict.fromkeys(sid for _, _, ids in asked for sid in ids)
        prompt = build_prompt(topic, section, asked, [sources[sid] for sid in cited])
        by_pair, by_claim = _collect(_judge(llm, prompt), asked)

    kept_claims: list[Claim] = list(section.claims[:trusted])
    results: list[ClaimVerification] = []
    for n, claim in numbered:
        checks: list[CitationCheck] = []
        for sid in claim.source_ids:
            source = sources.get(sid)
            if source is None:
                checks.append(CitationCheck(source_id=sid, supported=False, reason="source does not exist"))
            elif not _checkable(source):
                checks.append(
                    CitationCheck(source_id=sid, supported=False, reason="source has no readable text")
                )
            else:
                v = by_pair[(n, sid)]
                checks.append(CitationCheck(source_id=sid, supported=v.supported, reason=one_line(v.reason)))

        label, reason, parts = _label(checks, by_claim.get(n))
        verdict = ClaimVerification(
            text=claim.text, label=label, reason=reason, checks=checks, unsupported_parts=parts,
            attempt=attempt,
        )
        results.append(verdict)

        for check in checks:
            if not check.supported:
                log(f"claim {n}: removed citation {check.source_id} ({check.reason})")
        if not verdict.kept:
            log(f'claim {n} dropped ({label}: {reason}): "{_excerpt(claim.text)}"')
            continue
        keep = set(verdict.supported_ids)
        text = rewrite_citations(claim.text, lambda ids: [i for i in ids if i in keep], claim.source_ids)
        kept_claims.append(Claim(text=text or claim.text, source_ids=verdict.supported_ids))

    verification = SectionVerification(claims=results)
    if not kept_claims:
        log("no supported claims; section reset to planned for rewriting")
        return section.model_copy(update={"claims": [], "status": SectionStatus.PLANNED}), verification, errors
    return (
        section.model_copy(update={"claims": kept_claims, "status": SectionStatus.VERIFIED}),
        verification,
        errors,
    )


# --- node ------------------------------------------------------------------------------


def groundedness(
    verification: Mapping[str, SectionVerification], *, attempt: int | None = None
) -> float | None:
    """Share of checked claims labelled `supported` (None if nothing was checked).

    Counts every verdict, first drafts and verify-loop rewrites alike (claims rejected
    in round 0 stay in the history after a rewrite), or only those of `attempt`
    (0 = first drafts)."""
    claims = [
        c for v in verification.values() for c in v.claims if attempt is None or c.attempt == attempt
    ]
    return sum(c.label == "supported" for c in claims) / len(claims) if claims else None


def make_verify_node(llm: BaseChatModel | None = None, *, max_workers: int = MAX_WORKERS):
    """Verify node bound to `llm`.

    The default is `get_llm(temperature=0)`, created only when a claim needs checking.
    """
    if max_workers < 1:
        raise ValueError("max_workers must be at least 1")

    def verify(state: ResearchState) -> dict[str, Any]:
        sources = state.get("sources") or {}
        rewrites = state.get("rewrites") or {}
        jobs = [s for s in state["sections"].values() if s.status == SectionStatus.DRAFTED]
        if not jobs:
            return {}

        def rewritten(section: Section) -> RewriteRequest | None:
            """The handled rewrite request whose output this drafted section is (T015)."""
            request = rewrites.get(section.id)
            if request is None or request.pending:
                return None
            kept = request.kept
            return request if section.claims[: len(kept)] == kept else None

        change = state.get("pending_change")

        def trusted(section: Section) -> int:
            """Leading claims already verified: kept by a verify-loop rewrite (T015), or
            the section's claims before an add-subtopic / expand change (T019)."""
            request = rewritten(section)
            if request is not None:
                return len(request.kept)
            base = change_flows.base_claims(change, section)
            return len(base) if base is not None else 0

        def needs_llm(section: Section) -> bool:
            return any(
                _checkable(sources.get(sid))
                for c in section.claims[trusted(section):]
                for sid in c.source_ids
            )

        model = llm
        if model is None and any(needs_llm(s) for s in jobs):
            from core.llm import get_llm  # here so importing this module needs no API key

            model = get_llm(temperature=0)

        def run(section: Section):
            try:
                request = rewritten(section)
                return verify_section(
                    model,
                    state["topic"],
                    section,
                    sources,
                    trusted=trusted(section),
                    attempt=request.attempt if request is not None else 0,
                )
            except _BUG_TYPES:
                raise  # a bug in our code, not a failed LLM call
            except VerifyError as exc:
                return exc
            except Exception as exc:  # provider error for this section only; see below
                logger.warning("Verify LLM call failed for %s", section.id, exc_info=True)
                return exc

        # ContextThreadPoolExecutor copies the run's context into each worker, so the
        # LLM calls are traced as children of this node (a plain pool loses them).
        with ContextThreadPoolExecutor(max_workers=min(max_workers, len(jobs))) as pool:
            results = list(pool.map(run, jobs))

        # Fail loudly only on a run's first verify pass: once the verify loop (T015) has
        # started, the report already has verified sections, and the rewrite gate
        # restores a rewritten section whose re-check failed.
        failures = [r for r in results if isinstance(r, Exception)]
        if not rewrites and failures and len(failures) == sum(needs_llm(s) for s in jobs):
            raise failures[0]  # nothing could be checked: fail loudly

        errors: list[ErrorRecord] = []
        sections: dict[str, Section] = {}
        verification: dict[str, SectionVerification] = {}
        changed = False
        for section, result in zip(jobs, results, strict=True):
            if isinstance(result, VerifyError):
                message = f"[{section.id}] {result}; section left drafted"
                errors.append(ErrorRecord(node=NODE_NAME, message=message))
                continue
            if isinstance(result, Exception):
                message = (
                    f"[{section.id}] {_CALL_FAILED} ({type(result).__name__}: {result});"
                    " section left drafted"
                )
                errors.append(ErrorRecord(node=NODE_NAME, message=message))
                continue
            updated, verdicts, section_errors = result
            errors.extend(section_errors)
            sections[section.id] = updated
            previous = (state.get("verification") or {}).get(section.id)
            if rewritten(section) is not None and previous is not None:
                # Keep the earlier rounds' verdicts (incl. the rejected claims) for eval.
                verdicts = SectionVerification(claims=[*previous.claims, *verdicts.claims])
            verification[section.id] = verdicts
            changed = changed or updated.claims != section.claims

        update: dict[str, Any] = {}
        if sections:
            update["sections"] = sections
            update["verification"] = verification
        if changed:
            update["version"] = 1  # claims changed or dropped: report content
        if errors:
            update["errors"] = errors
        return update

    return verify


verify = make_verify_node()
