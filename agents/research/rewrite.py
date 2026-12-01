"""Verify loop (T015): send rejected claims back to the writer once, then drop them.

    verify -> request_rewrites -> writer -> verify -> request_rewrites -> END
                    |                                       |
                    +-- nothing to rewrite -> END           +-- limit reached -> END

Verify (T014) keeps only `supported` claims and logs every claim it drops. This
gate, which runs right after verify, looks at those verdicts: for every section
where verify rejected a claim (`partially_supported` or `unsupported`) it queues a
`RewriteRequest` in `state["rewrites"]` and routes back to the writer, which
rewrites only the rejected claims of those sections from the section's sources
(see `agents.research.writer.rewrite_section`). Verify then checks only the
corrected claims; the claims it kept before (`RewriteRequest.kept`) stay verified
and are not judged again. A section gets at most MAX_REWRITES rewrite rounds; after
that, whatever verify still rejects stays dropped (verify has logged it), and the run
ends. A writer pass on the loop only handles queued rewrites (no fresh drafts).

Failed re-check: the rewritten section (kept claims + corrected ones) is `DRAFTED`
until verify checks it again. If that check fails (provider error or malformed
answer), verify leaves it `DRAFTED` without failing the run, and this gate restores
the claims verify had kept before the rewrite (`RewriteRequest.kept`), back to
`VERIFIED` (or `PLANNED` if there were none), and logs it. So a rewrite can only add
verified claims, never lose them.

The limit is per section, not per run: a section whose first verify call failed (left
`DRAFTED`) is checked again on a loop pass and can then get its own rewrite round, so
a run makes at most one loop pass per section (in practice one).

Why the gate counts attempts, not the writer: the routing decision and the counter
live in the same node, so the loop ends after MAX_REWRITES rounds whatever the
writer or verify node does (stubs and test overrides included).

Since verify only ever keeps `supported` claims, no unsupported claim reaches the
report (`compile_report` shows `VERIFIED` sections only) with or without a rewrite;
the loop gives a rejected claim one chance to come back in a supported form.
"""

from collections.abc import Mapping

from langgraph.graph import END
from langgraph.types import Command

from agents.research.state import (
    ClaimVerification,
    ErrorRecord,
    ResearchState,
    RewriteRequest,
    SectionVerification,
)
from core.models import Section, SectionStatus

NODE_NAME = "request_rewrites"
WRITER_NODE = "writer"
MAX_REWRITES = 1  # ticket T015: "max 1 retry", then drop and log


def rejected_claims(verification: SectionVerification) -> list[ClaimVerification]:
    """The claims verify did not keep (`partially_supported` or `unsupported`) in the
    latest round; earlier rounds stay in the history but were already handled."""
    if not verification.claims:
        return []
    latest = max(claim.attempt for claim in verification.claims)
    return [claim for claim in verification.claims if claim.attempt == latest and not claim.kept]


def plan_rewrites(
    state: ResearchState, *, max_rewrites: int = MAX_REWRITES
) -> dict[str, RewriteRequest]:
    """New rewrite requests: one per checked section (not `DRAFTED`) with rejected
    claims that is still under the attempt limit and has no request waiting for the writer."""
    sections = state.get("sections") or {}
    previous: Mapping[str, RewriteRequest] = state.get("rewrites") or {}
    requests: dict[str, RewriteRequest] = {}
    for section_id, verification in (state.get("verification") or {}).items():
        section = sections.get(section_id)
        if section is None or section.status == SectionStatus.DRAFTED:
            continue  # gone, or not (re-)checked yet: its verdicts are stale
        rejected = rejected_claims(verification)
        if not rejected:
            continue
        before = previous.get(section_id)
        if before is not None and (before.pending or before.attempt >= max_rewrites):
            continue  # already queued, or out of attempts: verify's drop stands
        attempt = before.attempt + 1 if before is not None else 1
        kept = list(section.claims)
        requests[section_id] = RewriteRequest(attempt=attempt, rejected=rejected, kept=kept)
    return requests


def restore_unchecked(state: ResearchState) -> dict[str, Section]:
    """Rewritten sections that verify could not re-check (still `DRAFTED` after the
    writer handled their request), restored to the claims verified before the rewrite."""
    sections = state.get("sections") or {}
    restored: dict[str, Section] = {}
    for section_id, request in (state.get("rewrites") or {}).items():
        section = sections.get(section_id)
        if request.pending or section is None or section.status != SectionStatus.DRAFTED:
            continue
        status = SectionStatus.VERIFIED if request.kept else SectionStatus.PLANNED
        restored[section_id] = section.model_copy(update={"claims": list(request.kept), "status": status})
    return restored


def make_rewrite_gate(*, max_rewrites: int = MAX_REWRITES):
    """The node that runs after verify: queue rewrites and go back to the writer, or end."""
    if max_rewrites < 0:
        raise ValueError("max_rewrites must be at least 0")

    def request_rewrites(state: ResearchState) -> Command:
        update: dict = {}
        restored = restore_unchecked(state)
        if restored:
            update["sections"] = restored
            update["version"] = 1  # the unchecked rewritten claims are removed again
            update["errors"] = [
                ErrorRecord(
                    node=NODE_NAME,
                    message=(
                        f"[{sid}] re-check after rewrite failed; kept the {len(s.claims)}"
                        " claim(s) verified before it"
                    ),
                )
                for sid, s in restored.items()
            ]
        requests = plan_rewrites(state, max_rewrites=max_rewrites) if max_rewrites else {}
        if requests:
            update["rewrites"] = requests
        return Command(update=update or None, goto=WRITER_NODE if requests else END)

    return request_rewrites


request_rewrites = make_rewrite_gate()


__all__ = [
    "MAX_REWRITES",
    "NODE_NAME",
    "make_rewrite_gate",
    "plan_rewrites",
    "rejected_claims",
    "restore_unchecked",
    "request_rewrites",
]
