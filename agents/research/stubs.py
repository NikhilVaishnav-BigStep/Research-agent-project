"""Placeholder nodes so the research graph runs end to end before the real ones exist.

Every stub has been replaced in the default graph by its ticket: planner (T007),
search (T008), reader (T009), writer (T010), verify (T014). Tests pass them as node
overrides to run the graph without an LLM or network; they make no such calls.

They follow the state contract in agents/research/state.py: the planner replaces
`sections` (Overwrite), every other node returns only the sections it changed,
and `version` is returned as an increment.
"""

from typing import Any

from langgraph.types import Overwrite

from agents.research.state import Outline, OutlineSection, ResearchState
from core.models import SectionStatus


def planner(state: ResearchState) -> dict[str, Any]:
    """A new plan replaces all sections (see "When `sections` is replaced vs merged")."""
    outline = Outline(
        topic=state["topic"],
        sections=[OutlineSection(title="Overview", description=f"Overview of {state['topic']}.")],
    )
    return {
        "outline": outline,
        "sections": Overwrite(outline.to_sections()),
        "section_sources": Overwrite({}),
        "verification": Overwrite({}),
        "rewrites": Overwrite({}),
        "feedback": Overwrite([]),
        "changes": Overwrite([]),
        "pending_change": None,
    }


def search(state: ResearchState) -> dict[str, Any]:
    return {}


def reader(state: ResearchState) -> dict[str, Any]:
    return {}


def writer(state: ResearchState) -> dict[str, Any]:
    drafted = {
        sid: s.model_copy(update={"status": SectionStatus.DRAFTED})
        for sid, s in state["sections"].items()
        if s.status == SectionStatus.PLANNED
    }
    # Drafting changes report content: bump version by one (an increment, not a total).
    return {"sections": drafted, "version": 1} if drafted else {}


def verify(state: ResearchState) -> dict[str, Any]:
    """Marks drafted sections verified. A status-only change, so `version` is not bumped."""
    verified = {
        sid: s.model_copy(update={"status": SectionStatus.VERIFIED})
        for sid, s in state["sections"].items()
        if s.status == SectionStatus.DRAFTED
    }
    return {"sections": verified} if verified else {}
