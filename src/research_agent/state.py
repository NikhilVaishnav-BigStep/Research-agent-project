"""Shared LangGraph state for the Research & Report agent.

Design notes
------------
* ``sections`` and ``sources`` are dictionaries keyed by a stable id so a
  node can update one section (or one source) without rewriting the others.
  This is what lets a HITL change request ("make section 3 more detailed")
  re-run only the affected part of the report.
* Each section keeps the ids of the sources it uses (``source_ids``), so
  citations travel with the text from the start instead of being bolted on.
* ``feedback`` and ``errors`` are append-only logs; nodes return only the new
  entries and the reducer concatenates them.
* A node that must replace ``sections``/``sources`` wholesale (e.g. re-planning)
  returns ``langgraph.types.Overwrite(new_dict)``, which bypasses the reducer.
* ``version`` is a plain counter that a node bumps whenever the report content
  changes (outline approved, section rewritten, ...).
"""

from __future__ import annotations

from typing import Annotated, Literal, TypeVar

# typing_extensions (not typing) so pydantic can build JSON schemas for the
# graph on Python 3.11 (needed by LangGraph Studio / server).
from typing_extensions import NotRequired, TypedDict

# --------------------------------------------------------------------------
# Building blocks
# --------------------------------------------------------------------------

SectionStatus = Literal["planned", "researched", "drafted", "verified", "needs_revision"]


class OutlineSection(TypedDict):
    """One entry of the plan produced by the planner node."""

    id: str
    title: str
    description: str
    subtopics: list[str]


class Outline(TypedDict):
    """The research plan: an ordered list of sections for a topic."""

    topic: str
    sections: list[OutlineSection]


class Section(TypedDict):
    """A report section, stored independently so it can be edited alone."""

    id: str
    title: str
    description: str
    subtopics: list[str]
    status: SectionStatus
    content: NotRequired[str]
    source_ids: NotRequired[list[str]]


class Source(TypedDict):
    """A retrieved web source. ``id`` is what inline citations point at."""

    id: str
    url: str
    title: str
    snippet: NotRequired[str]
    content: NotRequired[str]
    section_ids: NotRequired[list[str]]
    retrieved_at: NotRequired[str]


class Feedback(TypedDict):
    """A human change request. ``section_id`` is None for report-wide edits."""

    instruction: str
    section_id: NotRequired[str | None]
    version: NotRequired[int]


class ErrorRecord(TypedDict):
    """A recoverable failure recorded by a node instead of crashing the run."""

    node: str
    message: str


# --------------------------------------------------------------------------
# Reducers
# --------------------------------------------------------------------------


T = TypeVar("T")


def merge_by_id(left: dict[str, T] | None, right: dict[str, T | None] | None) -> dict[str, T]:
    """Merge id-keyed dicts: entries in ``right`` replace the same id in ``left``.

    A value of ``None`` in ``right`` deletes that id, which lets a node drop a
    weak source or a removed section without resending the whole dict.
    """
    merged = dict(left or {})
    for key, value in (right or {}).items():
        if value is None:
            merged.pop(key, None)
        else:
            merged[key] = value
    return merged


def append_items(left: list[T] | None, right: list[T] | None) -> list[T]:
    """Concatenate append-only logs; ``None`` on either side counts as empty."""
    return [*(left or []), *(right or [])]


# --------------------------------------------------------------------------
# Graph state
# --------------------------------------------------------------------------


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
    """Return a fresh state for ``topic`` with every field initialised.

    Always start a run from this: ``version`` and ``outline`` have no reducer
    default, so an input like ``{"topic": ...}`` leaves them missing.
    """
    topic = topic.strip()
    if not topic:
        raise ValueError("topic must be a non-empty string")
    return ResearchState(
        topic=topic,
        outline=None,
        sections={},
        sources={},
        feedback=[],
        version=0,
        errors=[],
    )
