"""LangGraph state for the research agent.

    from agents.research.state import new_research_state

    state = new_research_state("State of electric two-wheelers in India")

Design:

* `sections` and `sources` are dicts keyed by ID (`Section.id`, `Source.id` from
  core/models.py). A node returns only the entries it changed and the `merge_by_id`
  reducer merges them in, so one section can be updated without touching the
  others (the basis for HITL section-level edits). A `None` value removes an ID.
* `outline` is the plan the user approves; its section IDs match the keys of `sections`.
* `section_sources` maps a section ID to the queries the search node ran for it and
  the IDs of the sources it found (`S1`, `S2`, ...; see agents/research/search.py).
  Merged by ID like `sections`, so one section can be re-searched on its own. An
  entry with fewer than MIN_SOURCES_PER_SECTION sources is incomplete and is
  searched again on the next run.
* `verification` maps a section ID to what the verify node (T014) found for each of
  its claims: per cited source, supported or not and why. Merged by ID; kept for
  the eval harness (citation validity, groundedness) and for showing the user why
  a claim or citation was removed. After a verify-loop rewrite (T015) the section's
  entry holds every round: the first draft's verdicts (rejected claims included)
  followed by the rewritten claims' verdicts (`ClaimVerification.attempt`).
* `rewrites` maps a section ID to its verify-loop rewrite request (T015): the claims
  verify rejected, which rewrite attempt it is, and whether the writer has handled
  it yet. Merged by ID; a section with a request at the attempt limit is never sent
  back again, so the loop always ends (see agents/research/rewrite.py).
* `feedback` and `errors` are append-only logs: nodes return only new entries.
* `changes` (T018) is the append-only log of handled change requests, one
  `ChangeRequest` per `feedback` entry, in order: how the feedback router classified
  it, which sections it targeted and which were updated. `feedback` entries beyond
  `len(changes)` are still to be handled. `pending_change` holds the request whose
  section update is in progress (None otherwise). See agents/research/feedback.py.
* `version` counts report content changes (section text, claims, sources). It uses
  the `add_version` reducer: a node returns the *increment* (normally `1`), never
  the new total, so two edits in the same step both count and none is lost to a
  read-modify-write. Status-only changes (e.g. verify marking a section
  verified) do not bump it.

Checkpointing: build checkpointers with `serde=checkpoint_serde()`, e.g.
`InMemorySaver(serde=checkpoint_serde())`. It allowlists the models the state
holds; LangGraph warns about (and will soon block) loading unlisted types.

When `sections` is replaced vs merged:

* **Planning replaces.** The planner produces a whole new outline, so it returns
  `sections=Overwrite(outline.to_sections())` (and `section_sources=Overwrite({})`,
  `verification=Overwrite({})`, `rewrites=Overwrite({})` so results of dropped sections go too,
  and `feedback=Overwrite([])`, `changes=Overwrite([])`, `pending_change=None`, since change
  requests belong to the report they were made on). Otherwise sections from an older
  plan would survive a replan. It runs at the start of a run (and when the user
  edits the outline before approving it), before any section has content, so
  nothing is wiped. Replanning a report that already has written sections is a
  deliberate reset and discards them.
* **Everything else merges.** Search, read, write, verify and HITL section edits
  return only the sections they changed (plain dict), so the other sections
  stay untouched. They must never return `Overwrite`.
"""

from typing import Annotated, Literal, TypeVar

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from pydantic import BaseModel, ConfigDict, Field, model_validator

# typing_extensions (not typing) so pydantic can build the graph's JSON schema on Python 3.11.
from typing_extensions import TypedDict

from core.models import Claim, Section, Source, slugify

T = TypeVar("T")


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class OutlineSection(_Model):
    """One planned section: what to cover and which subtopics to research."""

    id: str = Field(default="", description="Stable ID; derived from the title like Section.id.")
    title: str = Field(min_length=1)
    description: str = ""
    subtopics: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _derive_id(self) -> "OutlineSection":
        if not self.id:
            self.id = slugify(self.title)
        if not self.id:
            raise ValueError("section id could not be derived from the title; pass one explicitly")
        return self

    def to_section(self) -> Section:
        """A planned (not yet written) report section for this outline entry."""
        return Section(id=self.id, title=self.title, description=self.description)


class Outline(_Model):
    """The research plan for a topic: ordered sections with subtopics."""

    topic: str = Field(min_length=1)
    sections: list[OutlineSection] = Field(default_factory=list)

    @model_validator(mode="after")
    def _unique_ids(self) -> "Outline":
        ids = [s.id for s in self.sections]
        duplicates = sorted({i for i in ids if ids.count(i) > 1})
        if duplicates:
            raise ValueError(f"duplicate section ids in outline: {duplicates}")
        return self

    def to_sections(self) -> dict[str, Section]:
        return {s.id: s.to_section() for s in self.sections}


class SectionSources(_Model):
    """What the search node found for one section."""

    queries: list[str] = Field(default_factory=list)
    source_ids: list[str] = Field(default_factory=list, description="Keys of `ResearchState.sources`.")


class CitationCheck(_Model):
    """Whether one cited source supports a claim."""

    source_id: str = Field(min_length=1)
    supported: bool
    reason: str = ""


VerdictLabel = Literal["supported", "partially_supported", "unsupported"]


class ClaimVerification(_Model):
    """Verify's verdict on one drafted claim.

    `label`: `supported` = every statement is backed by a cited source (the claim is
    kept); `partially_supported` = some cited source backs part of it, but not all of
    it; `unsupported` = no cited source backs it. Only `supported` claims are kept.
    """

    text: str = Field(description="The claim as drafted, before unsupported citations were removed.")
    label: VerdictLabel
    reason: str = Field(min_length=1, description="Why the claim got its label.")
    checks: list[CitationCheck] = Field(default_factory=list, description="One per cited source.")
    unsupported_parts: list[str] = Field(default_factory=list)
    attempt: int = Field(default=0, ge=0, description="0 = first draft; n = the n-th verify-loop rewrite (T015).")

    @property
    def kept(self) -> bool:
        return self.label == "supported"

    @property
    def supported_ids(self) -> list[str]:
        return [c.source_id for c in self.checks if c.supported]


class SectionVerification(_Model):
    """Verify's verdicts for every claim of one section, in claim order."""

    claims: list[ClaimVerification] = Field(default_factory=list)


class RewriteRequest(_Model):
    """Claims verify rejected in one section, sent back to the writer (T015).

    `attempt` counts rewrite rounds for the section (1 = first rewrite). `kept` holds
    the claims verify kept before the rewrite: if verify cannot re-check the rewritten
    section, the gate restores them, so a failed re-check never loses verified text.
    The writer sets `pending=False` once it has handled the request, whatever the outcome.
    """

    attempt: int = Field(ge=1)
    rejected: list[ClaimVerification] = Field(min_length=1)
    kept: list[Claim] = Field(default_factory=list)
    pending: bool = True


class Feedback(_Model):
    """A user change request. `section_id=None` means it applies to the whole report."""

    instruction: str = Field(min_length=1)
    section_id: str | None = None


ChangeType = Literal["add_subtopic", "expand_section", "replace_sources", "unsupported"]
ChangeStatus = Literal["pending", "applied", "partial", "failed", "unsupported"]


class ChangeRequest(_Model):
    """How one `Feedback` entry was handled by the feedback router (T018).

    `change_type` is one of the brief's change requests (or `unsupported`) and
    `section_ids` the sections it targets. `status`: `pending` while the update runs,
    `applied` (every target updated), `partial` (some kept their previous version),
    `failed` (none updated, or the request could not be classified) or `unsupported`.
    `updated` / `kept` list the targets that were rewritten / left as they were. The flow
    of each change type is in agents/research/change_flows.py (T019).
    """

    instruction: str = Field(min_length=1)
    change_type: ChangeType = "unsupported"
    section_ids: list[str] = Field(default_factory=list)
    subtopic: str = Field(default="", description="The subtopic to add, for add_subtopic.")
    reason: str = ""
    status: ChangeStatus = "pending"
    updated: list[str] = Field(default_factory=list)
    kept: list[str] = Field(default_factory=list)
    replaced_sources: dict[str, list[str]] = Field(
        default_factory=dict,
        description="replace_sources (T019): per target section, the weak source IDs it no longer uses.",
    )
    base_claims: dict[str, list[Claim]] = Field(
        default_factory=dict,
        description=(
            "Append flows (T019): each target's claims before the change, which stay. Set only"
            " on the update subgraph's copy; empty in `changes`."
        ),
    )


class ErrorRecord(_Model):
    """A recoverable failure a node logged instead of crashing the run."""

    node: str = Field(min_length=1)
    message: str = Field(min_length=1)


def merge_by_id(left: dict[str, T] | None, right: dict[str, T | None] | None) -> dict[str, T]:
    """Reducer for ID-keyed dicts: entries in `right` replace the same ID; `None` deletes it."""
    merged = dict(left or {})
    for key, value in (right or {}).items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def add_version(left: int | None, right: int | None) -> int:
    """Reducer for `version`: adds the increment a node returns (`None` counts as 0)."""
    return (left or 0) + (right or 0)


def append_items(left: list[T] | None, right: list[T] | None) -> list[T]:
    """Reducer for append-only logs; `None` on either side counts as empty."""
    return [*(left or []), *(right or [])]


class ResearchState(TypedDict):
    """State shared by every node of the research graph."""

    topic: str
    outline: Outline | None
    sections: Annotated[dict[str, Section], merge_by_id]
    sources: Annotated[dict[str, Source], merge_by_id]
    section_sources: Annotated[dict[str, SectionSources], merge_by_id]
    verification: Annotated[dict[str, SectionVerification], merge_by_id]
    rewrites: Annotated[dict[str, RewriteRequest], merge_by_id]
    feedback: Annotated[list[Feedback], append_items]
    changes: Annotated[list[ChangeRequest], append_items]
    pending_change: ChangeRequest | None
    version: Annotated[int, add_version]
    errors: Annotated[list[ErrorRecord], append_items]


# Every model type stored in ResearchState (nested models are dumped as dicts,
# but enums inside them are kept as enums, so they are listed too).
CHECKPOINT_TYPES: tuple[tuple[str, str], ...] = (
    ("core.models", "Claim"),
    ("core.models", "Section"),
    ("core.models", "SectionStatus"),
    ("core.models", "Source"),
    (__name__, "ChangeRequest"),
    (__name__, "CitationCheck"),
    (__name__, "ClaimVerification"),
    (__name__, "ErrorRecord"),
    (__name__, "Feedback"),
    (__name__, "Outline"),
    (__name__, "OutlineSection"),
    (__name__, "RewriteRequest"),
    (__name__, "SectionSources"),
    (__name__, "SectionVerification"),
)


def checkpoint_serde() -> JsonPlusSerializer:
    """Serializer for checkpointers that allows exactly the models in ResearchState."""
    return JsonPlusSerializer(allowed_msgpack_modules=CHECKPOINT_TYPES)


def new_research_state(topic: str) -> ResearchState:
    """A fresh state with every field set. Always start a run from this:
    `outline` has no reducer default."""
    topic = topic.strip()
    if not topic:
        raise ValueError("topic must not be empty")
    return ResearchState(
        topic=topic,
        outline=None,
        sections={},
        sources={},
        section_sources={},
        verification={},
        rewrites={},
        feedback=[],
        changes=[],
        pending_change=None,
        version=0,
        errors=[],
    )
