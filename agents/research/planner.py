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
from langchain_core.runnables import RunnableConfig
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


def _section_id(title: str, position: int, taken: set[str]) -> str:
    """Slug of the title, or `section-{position}` when the slug is empty
    (`slugify` is ASCII-only, so e.g. Hindi titles have no slug)."""
    section_id = slugify(title) or f"section-{position}"
    candidate, n = section_id, 2
    while candidate in taken:  # a fallback ID may clash with a real "Section N" title
        candidate, n = f"{section_id}-{n}", n + 1
    return candidate


def build_outline(topic: str, plan: PlannerOutput) -> Outline:
    """Validate and clean the LLM's plan.

    - Drops sections whose title has no letters or digits, or repeats an earlier
      title (or its slug). Titles in any script are kept; IDs fall back to
      `section-{n}` when the title has no ASCII slug.
    - Keeps at most MAX_SUBTOPICS subtopics per section, dropping blanks and
      subtopics already used by an earlier section; only kept subtopics count
      as used. Sections left without subtopics are dropped.
    - With more than MAX_SECTIONS sections, keeps the first MAX_SECTIONS - 1 and
      the last one, so the closing (outlook / conclusions) section survives.
    - Raises PlannerError if fewer than MIN_SECTIONS remain.
    """
    kept: list[tuple[str, str, list[str]]] = []  # (title, description, subtopics)
    seen_titles: set[str] = set()
    seen_slugs: set[str] = set()
    seen_subtopics: set[str] = set()
    for planned in plan.sections:
        title = _clean(planned.title)
        title_key, slug = title.casefold(), slugify(title)
        has_text = any(ch.isalnum() for ch in title)  # any script, so Hindi titles count
        if not has_text or title_key in seen_titles or (slug and slug in seen_slugs):
            continue
        subtopics: list[str] = []
        for raw in planned.subtopics:
            if len(subtopics) == MAX_SUBTOPICS:
                break  # extra subtopics are discarded and must not block later sections
            subtopic = _clean(raw)
            key = subtopic.casefold()
            if subtopic and key not in seen_subtopics:
                seen_subtopics.add(key)
                subtopics.append(subtopic)
        if not subtopics:
            continue
        seen_titles.add(title_key)
        if slug:
            seen_slugs.add(slug)
        kept.append((title, _clean(planned.description), subtopics))

    if len(kept) > MAX_SECTIONS:
        kept = kept[: MAX_SECTIONS - 1] + kept[-1:]
    if len(kept) < MIN_SECTIONS:
        raise PlannerError(
            f"outline for {topic!r} has {len(kept)} usable sections; need {MIN_SECTIONS}-{MAX_SECTIONS}"
        )

    sections: list[OutlineSection] = []
    taken: set[str] = set()
    for position, (title, description, subtopics) in enumerate(kept, start=1):
        section_id = _section_id(title, position, taken)
        taken.add(section_id)
        sections.append(
            OutlineSection(id=section_id, title=title, description=description, subtopics=subtopics)
        )
    return Outline(topic=topic, sections=sections)


def generate_outline(
    topic: str, llm: BaseChatModel | None = None, *, config: RunnableConfig | None = None
) -> Outline:
    """Ask the LLM for an outline of `topic` and return it validated.

    `config` is for top-level calls only (e.g. `run_config(...)` from core.tracing); inside
    the graph, leave it out so the call inherits the graph run's tags.
    """
    from core.llm import get_llm  # here so importing this module needs no API key

    llm = llm or get_llm()
    structured = llm.with_structured_output(PlannerOutput)
    messages = [SystemMessage(load_system_prompt()), HumanMessage(f"Topic: {topic}")]
    try:
        result = structured.invoke(messages, config=config)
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
        # Overwrite so re-planning leaves no sections (or search results) from an older outline.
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

    return planner


planner = make_planner_node()


if __name__ == "__main__":
    import uuid

    from core.tracing import run_config

    for arg in sys.argv[1:] or ["State of electric two-wheelers in India"]:
        cfg = run_config("research", topic=arg, thread_id=str(uuid.uuid4()))
        print(generate_outline(arg, config=cfg).model_dump_json(indent=2))
