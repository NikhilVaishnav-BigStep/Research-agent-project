"""Planner node: topic -> outline.

The LLM (from `core.llm.get_llm()`) returns a `PlannerOutput` through structured
output. `build_outline` turns it into a validated `Outline` with 4-6
non-overlapping sections, and the node writes the outline plus one planned
`Section` per entry into the state. The system prompt lives in `prompts/planner.md`.

    python -m agents.research.planner "State of electric two-wheelers in India"

prints the outline JSON for a topic (needs an API key in `.env`).

Bad or missing LLM output raises `PlannerError`; the graph retries the node
(see `agents/research/graph.py`).
"""

import sys
from functools import lru_cache
from typing import Any

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.types import Overwrite
from pydantic import BaseModel, Field, ValidationError

from agents.research.state import Outline, OutlineSection, ResearchState
from core.config import PROJECT_ROOT
from core.models import slugify

PROMPT_PATH = PROJECT_ROOT / "prompts" / "planner.md"

MIN_SECTIONS = 4
MAX_SECTIONS = 6
MAX_SUBTOPICS = 5


class PlannedSection(BaseModel):
    """One section of the research report."""

    title: str = Field(description="Short section heading, a few words.")
    description: str = Field(description="One or two sentences on what this section must cover.")
    subtopics: list[str] = Field(description="2-5 specific subtopics or questions to research for this section.")


class PlannerOutput(BaseModel):
    """Outline of a research report on the given topic."""

    sections: list[PlannedSection] = Field(
        description="4-6 non-overlapping sections in reading order, from background to outlook."
    )


class PlannerError(Exception):
    """The LLM did not return a usable outline. Retried by the graph."""


@lru_cache
def load_system_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").strip()


def _clean(text: str) -> str:
    return " ".join(text.split())


def build_outline(topic: str, plan: PlannerOutput) -> Outline:
    """Validate and clean the LLM's plan.

    Drops sections with an empty or repeated title (same ID), subtopics that are
    blank or already used by an earlier section, and sections left without
    subtopics. Keeps at most MAX_SECTIONS. Raises PlannerError if fewer than
    MIN_SECTIONS remain.
    """
    sections: list[OutlineSection] = []
    seen_ids: set[str] = set()
    seen_subtopics: set[str] = set()
    for planned in plan.sections:
        title = _clean(planned.title)
        section_id = slugify(title)
        if not section_id or section_id in seen_ids:
            continue
        subtopics: list[str] = []
        for raw in planned.subtopics:
            subtopic = _clean(raw)
            key = subtopic.lower()
            if subtopic and key not in seen_subtopics:
                seen_subtopics.add(key)
                subtopics.append(subtopic)
        if not subtopics:
            continue
        seen_ids.add(section_id)
        sections.append(
            OutlineSection(
                id=section_id,
                title=title,
                description=_clean(planned.description),
                subtopics=subtopics[:MAX_SUBTOPICS],
            )
        )
        if len(sections) == MAX_SECTIONS:
            break
    if len(sections) < MIN_SECTIONS:
        raise PlannerError(
            f"outline for {topic!r} has {len(sections)} usable sections; need {MIN_SECTIONS}-{MAX_SECTIONS}"
        )
    return Outline(topic=topic, sections=sections)


def generate_outline(topic: str, llm: BaseChatModel | None = None) -> Outline:
    """Ask the LLM for an outline of `topic` and return it validated."""
    from core.llm import get_llm  # here so importing this module needs no API key

    llm = llm or get_llm()
    structured = llm.with_structured_output(PlannerOutput)
    messages = [SystemMessage(load_system_prompt()), HumanMessage(f"Topic: {topic}")]
    try:
        result = structured.invoke(messages)
        if result is None:  # tool-calling parsers return None when the model answers in prose
            raise PlannerError("LLM returned no structured outline")
        plan = result if isinstance(result, PlannerOutput) else PlannerOutput.model_validate(result)
    except (ValidationError, OutputParserException) as exc:
        raise PlannerError(f"LLM returned a malformed outline: {exc}") from exc
    return build_outline(topic, plan)


def make_planner_node(llm: BaseChatModel | None = None):
    """Planner node bound to `llm` (default: `get_llm()`, created on each call)."""

    def planner(state: ResearchState) -> dict[str, Any]:
        outline = generate_outline(state["topic"], llm)
        # Overwrite so re-planning leaves no sections from an older outline.
        return {"outline": outline, "sections": Overwrite(outline.to_sections())}

    return planner


planner = make_planner_node()


if __name__ == "__main__":
    for arg in sys.argv[1:] or ["State of electric two-wheelers in India"]:
        print(generate_outline(arg).model_dump_json(indent=2))
