"""Placeholder nodes so the research graph runs end to end before the real ones exist.

Each stub is replaced by its ticket: planner (T007), search (T008), reader (T009),
writer (T010), verify (T014). They make no LLM or network calls.
"""

from typing import Any

from langgraph.types import Overwrite

from agents.research.state import Outline, OutlineSection, ResearchState
from core.models import SectionStatus


def planner(state: ResearchState) -> dict[str, Any]:
    outline = Outline(
        topic=state["topic"],
        sections=[OutlineSection(title="Overview", description=f"Overview of {state['topic']}.")],
    )
    return {"outline": outline, "sections": Overwrite(outline.to_sections())}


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
    return {"sections": drafted, "version": state["version"] + 1} if drafted else {}


def verify(state: ResearchState) -> dict[str, Any]:
    verified = {
        sid: s.model_copy(update={"status": SectionStatus.VERIFIED})
        for sid, s in state["sections"].items()
        if s.status == SectionStatus.DRAFTED
    }
    return {"sections": verified} if verified else {}
