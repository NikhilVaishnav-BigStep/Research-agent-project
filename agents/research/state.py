"""LangGraph state for the research agent.

    from agents.research.state import new_research_state

    state = new_research_state("State of electric two-wheelers in India")

Design:

* `sections` and `sources` are dicts keyed by ID (`Section.id`, `Source.id` from
  core/models.py). A node returns only the entries it changed and the `merge_by_id`
  reducer merges them in, so one section can be updated without touching the
  others (the basis for HITL section-level edits). A `None` value removes an ID.
  To replace the whole dict (e.g. re-planning), return `langgraph.types.Overwrite(...)`.
* `outline` is the plan the user approves; its section IDs match the keys of `sections`.
* `feedback` and `errors` are append-only logs: nodes return only new entries.
* `version` is bumped by a node whenever report content changes.
"""

from typing import Annotated, TypeVar

from pydantic import BaseModel, ConfigDict, Field, model_validator

# typing_extensions (not typing) so pydantic can build the graph's JSON schema on Python 3.11.
from typing_extensions import TypedDict

from core.models import Section, Source, slugify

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


class Feedback(_Model):
    """A user change request. `section_id=None` means it applies to the whole report."""

    instruction: str = Field(min_length=1)
    section_id: str | None = None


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


def append_items(left: list[T] | None, right: list[T] | None) -> list[T]:
    """Reducer for append-only logs; `None` on either side counts as empty."""
    return [*(left or []), *(right or [])]


class ResearchState(TypedDict):
    """State shared by every node of the research graph."""

    topic: str
    outline: Outline | None
    sections: Annotated[dict[str, Section], merge_by_id]
    sources: Annotated[dict[str, Source], merge_by_id]
    feedback: Annotated[list[Feedback], append_items]
    version: int
    errors: Annotated[list[ErrorRecord], append_items]


def new_research_state(topic: str) -> ResearchState:
    """A fresh state with every field set. Always start a run from this:
    `outline` and `version` have no reducer default."""
    topic = topic.strip()
    if not topic:
        raise ValueError("topic must not be empty")
    return ResearchState(
        topic=topic, outline=None, sections={}, sources={}, feedback=[], version=0, errors=[]
    )
