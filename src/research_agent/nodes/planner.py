"""Planner node: topic -> outline.

The LLM returns a ``PlannerOutput`` via structured output; the node then
cleans it up and writes two things into ``ResearchState``:

* ``outline``  - the ordered plan, which the user reviews/approves (HITL).
* ``sections`` - one ``Section`` per planned section, keyed by a stable id
  (``s1``, ``s2``, ...), so later nodes can research and write each one
  independently. Written with ``Overwrite`` so re-planning never leaves
  sections from an older outline behind.

Caching: the raw ``PlannerOutput`` is cached per (model, prompt/schema
fingerprint, normalised topic). A topic planned recently is served from the
cache without calling the LLM. Only successful, valid plans are stored.

Failures raise ``PlannerError`` (bad or missing LLM output), which the graph's
retry policy retries; nothing is written to state or cache on failure.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from typing import Any

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from langgraph.cache.base import BaseCache
from langgraph.types import Overwrite
from pydantic import BaseModel, Field, ValidationError

from research_agent.cache import cache_get, cache_set, normalize_text
from research_agent.state import Outline, OutlineSection, ResearchState, Section

MAX_SECTIONS = 8
MAX_SUBTOPICS = 6


class PlannedSection(BaseModel):
    """One section of the research report."""

    title: str = Field(description="Short section heading.")
    description: str = Field(
        description="One or two sentences on what this section must cover."
    )
    subtopics: list[str] = Field(
        description="2-5 specific subtopics or questions to research for this section."
    )


class PlannerOutput(BaseModel):
    """Outline of a research report on the given topic."""

    sections: list[PlannedSection] = Field(
        description="4-7 sections in reading order, from context to conclusions."
    )


SYSTEM_PROMPT = """\
You are a research planner. Break the user's topic into an outline for a \
factual, well-cited research report.

Guidelines:
- Produce 4-7 sections in a logical reading order (background first, outlook \
or conclusions last).
- Sections must not overlap; each covers a distinct aspect of the topic.
- Give every section 2-5 concrete subtopics that can each be answered by a web \
search (specific entities, metrics, time frames or questions, not vague themes).
- Stay on the topic as stated; do not invent facts, figures or sources here. \
This is only the plan."""

HUMAN_TEMPLATE = "Topic: {topic}"

CACHE_NAMESPACE = ("planner",)
# Bump when anything that changes the cached plan's meaning changes and is not
# captured by the fingerprint below.
CACHE_VERSION = 1


def _fingerprint() -> str:
    """Hash of everything the model sees besides the topic."""
    payload = json.dumps(
        {
            "v": CACHE_VERSION,
            "system": SYSTEM_PROMPT,
            "human": HUMAN_TEMPLATE,
            "schema": PlannerOutput.model_json_schema(),
        },
        sort_keys=True,
    )
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def planner_cache_key(model_id: str, topic: str) -> str:
    return f"{model_id}|{_fingerprint()}|{normalize_text(topic)}"


class PlannerError(RuntimeError):
    """The LLM did not return a usable outline (retryable)."""


def _clean(items: list[str], limit: int) -> list[str]:
    """Strip blanks and case-insensitive duplicates, keep order, cap length."""
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        text = item.strip()
        key = text.lower()
        if text and key not in seen:
            seen.add(key)
            out.append(text)
    return out[:limit]


def build_outline(topic: str, plan: PlannerOutput) -> Outline:
    """Turn raw LLM output into a validated ``Outline`` with stable ids.

    Sections without a title or without any subtopic are dropped; at least
    one usable section must remain.
    """
    sections: list[OutlineSection] = []
    seen_titles: set[str] = set()
    for planned in plan.sections:
        title = planned.title.strip()
        subtopics = _clean(planned.subtopics, MAX_SUBTOPICS)
        if not title or title.lower() in seen_titles or not subtopics:
            continue
        seen_titles.add(title.lower())
        sections.append(
            OutlineSection(
                id=f"s{len(sections) + 1}",
                title=title,
                description=planned.description.strip(),
                subtopics=subtopics,
            )
        )
        if len(sections) == MAX_SECTIONS:
            break
    if not sections:
        raise PlannerError(f"Planner returned no usable sections for topic {topic!r}")
    return Outline(topic=topic, sections=sections)


def outline_to_sections(outline: Outline) -> dict[str, Section]:
    return {
        s["id"]: Section(
            id=s["id"],
            title=s["title"],
            description=s["description"],
            subtopics=list(s["subtopics"]),
            status="planned",
        )
        for s in outline["sections"]
    }


def _call_llm(structured_llm, topic: str) -> PlannerOutput:
    try:
        result = structured_llm.invoke(
            [SystemMessage(SYSTEM_PROMPT), HumanMessage(HUMAN_TEMPLATE.format(topic=topic))]
        )
        if result is None:  # tool-calling parsers return None when the model answers in prose
            raise PlannerError("LLM returned no structured outline")
        if not isinstance(result, PlannerOutput):
            result = PlannerOutput.model_validate(result)
    except (ValidationError, OutputParserException) as exc:
        raise PlannerError(f"LLM returned a malformed outline: {exc}") from exc
    return result


def make_planner_node(
    llm: BaseChatModel,
    *,
    model_id: str,
    cache: BaseCache | None = None,
    cache_ttl: int | None = None,
) -> Callable[[ResearchState], dict[str, Any]]:
    """Create the planner node bound to ``llm``.

    ``model_id`` is part of the cache key (a different model gives a
    different plan). ``cache=None`` disables caching.
    """
    structured_llm = llm.with_structured_output(PlannerOutput)

    def planner(state: ResearchState) -> dict[str, Any]:
        topic = state["topic"].strip()
        if not topic:
            raise ValueError("Cannot plan an empty topic")

        key = planner_cache_key(model_id, topic)
        plan: PlannerOutput | None = None
        if cache is not None:
            cached = cache_get(cache, CACHE_NAMESPACE, key)
            if cached is not None:
                try:
                    plan = PlannerOutput.model_validate(cached)
                except ValidationError:
                    plan = None  # unreadable entry: treat as a miss

        from_cache = plan is not None
        if plan is None:
            plan = _call_llm(structured_llm, topic)

        outline = build_outline(topic, plan)  # raises before anything is cached
        if cache is not None and not from_cache:
            cache_set(cache, CACHE_NAMESPACE, key, plan.model_dump(), cache_ttl)

        return {"outline": outline, "sections": Overwrite(outline_to_sections(outline))}

    return planner
