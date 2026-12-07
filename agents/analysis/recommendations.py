"""Recommendations node (T029): takeaways, opportunities, risks and next steps.

One LLM call (`core.llm.get_llm(temperature=0)`, system prompt
`prompts/recommendations.md`) reads the topic, the overall sentiment (if any) and every
written report section (ID, title, sentiment label, plain text with citation markers
stripped, capped at MAX_SECTION_CHARS), tagged and escaped like the other prompts, and
returns four lists of items. Each item names the report sections it rests on.

Traceability: every item must cite at least one real report section.

* A cited ID that is not a written section of the report is dropped (a title that
  exactly matches a section, ignoring case, is mapped to its ID, since models
  sometimes answer with titles). Dropped citations are logged to `errors`.
* An item left without a valid section is dropped and logged: no section, no item.
* Item text is collapsed to one line, capped at MAX_ITEM_CHARS; blank and repeated
  items are dropped; each list keeps at most MAX_ITEMS_PER_CATEGORY.
* The graph checks the result again (`Recommendations.check_sections`), so a bug here
  cannot ship an untraceable item.

Results: `state["recommendations"]` (`Recommendations`). The node always makes its
call: `new_analysis_state` resets every result, so each `run_analysis` redoes the whole
analysis (sentiment included) for the report it is given.

Failures: a malformed answer (no structured output, invalid shape) or an answer with no
usable item raises `RecommendationsError`, and provider errors propagate, so the run
fails loudly and can be retried; nothing partial is stored. Bugs always propagate.
`ConfigError` (missing key) is raised before any call.
"""

import logging
from functools import lru_cache
from typing import Any

from langchain_core.exceptions import OutputParserException
from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import BaseModel, Field, ValidationError

from agents.analysis.state import (
    AnalysisState,
    OverallSentiment,
    RecommendationItem,
    Recommendations,
    SectionSentiment,
    section_text,
)
from agents.research.prompting import escape_attr, escape_text, one_line
from agents.research.state import ErrorRecord
from core.config import PROJECT_ROOT
from core.markdown import escape_markdown
from core.models import Report

logger = logging.getLogger(__name__)

NODE_NAME = "recommendations"
PROMPT_PATH = PROJECT_ROOT / "prompts" / "recommendations.md"
CATEGORIES: tuple[str, ...] = ("takeaways", "opportunities", "risks", "next_steps")
CATEGORY_TITLES = {
    "takeaways": "Key takeaways",
    "opportunities": "Opportunities",
    "risks": "Risks",
    "next_steps": "Suggested next steps",
}
MAX_ITEMS_PER_CATEGORY = 5
MAX_ITEM_CHARS = 300
MAX_SECTION_CHARS = 2000  # per section in the prompt; keeps one call within free-tier limits
_MALFORMED = "LLM returned"


class DraftItem(BaseModel):
    """One item as the LLM returns it (validated and cleaned before it is stored)."""

    text: str = Field(description="One short sentence of plain text.")
    section_ids: list[str] = Field(description="id attributes of the sections this item rests on (at least one).")


class RecommendationsDraft(BaseModel):
    """The LLM's answer."""

    takeaways: list[DraftItem] = Field(default_factory=list, description="Most important findings.")
    opportunities: list[DraftItem] = Field(default_factory=list, description="Openings and favourable developments.")
    risks: list[DraftItem] = Field(default_factory=list, description="Problems, threats and uncertainties.")
    next_steps: list[DraftItem] = Field(default_factory=list, description="Concrete actions for the reader.")


class RecommendationsError(Exception):
    """The LLM did not return usable recommendations."""

    def __init__(self, message: str, *, reason: str):
        super().__init__(message)
        self.reason = reason


@lru_cache
def system_prompt() -> str:
    return PROMPT_PATH.read_text(encoding="utf-8").strip()


def _clip(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3].rstrip() + "..."


def build_prompt(
    report: Report,
    sentiments: dict[str, SectionSentiment] | None = None,
    overall: OverallSentiment | None = None,
) -> str:
    """The user message: topic, overall sentiment and every written section, tagged and escaped."""
    sentiments = sentiments or {}
    parts = [f"<topic>{escape_text(one_line(report.topic))}</topic>"]
    if overall is not None:
        parts.append(
            f'<overall_sentiment label="{overall.label}">{escape_text(overall.justification)}</overall_sentiment>'
        )
    sections = []
    for section in report.sections:
        if not section.claims:
            continue
        label = sentiments[section.id].label if section.id in sentiments else "unknown"
        sections.append(
            f'<section id="{escape_attr(section.id)}" title="{escape_attr(one_line(section.title))}" '
            f'sentiment="{label}">\n{escape_text(_clip(section_text(section), MAX_SECTION_CHARS))}\n</section>'
        )
    parts.append("<sections>\n" + "\n".join(sections) + "\n</sections>")
    return "\n\n".join(parts)


def _ask(llm: BaseChatModel, prompt: str) -> RecommendationsDraft:
    try:
        result = llm.with_structured_output(RecommendationsDraft).invoke(
            [SystemMessage(system_prompt()), HumanMessage(prompt)]
        )
        if result is None:  # tool-calling parsers return None when the model answers in prose
            raise RecommendationsError(f"{_MALFORMED} no structured recommendations", reason="no_structured_output")
        if isinstance(result, RecommendationsDraft):
            return result
        return RecommendationsDraft.model_validate(result)
    except (ValidationError, OutputParserException) as exc:
        raise RecommendationsError(f"{_MALFORMED} malformed recommendations: {exc}", reason="malformed_output") from exc


def clean_draft(draft: RecommendationsDraft, report: Report) -> tuple[Recommendations, list[str]]:
    """Keep only traceable items. Returns the recommendations and one message per drop.

    Raises:
        RecommendationsError: No item survived.
    """
    written = [s for s in report.sections if s.claims]
    by_key = {s.id: s.id for s in written}
    by_key.update({one_line(s.title).casefold(): s.id for s in written if one_line(s.title).casefold() not in by_key})
    problems: list[str] = []
    kept: dict[str, list[RecommendationItem]] = {}
    for category in CATEGORIES:
        items: list[RecommendationItem] = []
        seen: set[str] = set()
        for n, item in enumerate(getattr(draft, category), start=1):
            where = f"{category} item {n}"
            text = _clip(one_line(item.text), MAX_ITEM_CHARS)
            if not text or text.casefold() in seen:
                continue
            ids: list[str] = []
            unknown: list[str] = []
            for raw in item.section_ids:
                key = one_line(raw)
                sid = by_key.get(key) or by_key.get(key.casefold())
                if sid is None:
                    unknown.append(key)
                elif sid not in ids:
                    ids.append(sid)
            if unknown:
                problems.append(f"{where}: dropped citation(s) of unknown section(s): {', '.join(unknown)}")
            if not ids:
                problems.append(f"{where}: dropped, it cites no section of the report")
                continue
            if len(items) == MAX_ITEMS_PER_CATEGORY:
                problems.append(f"{category}: kept the first {MAX_ITEMS_PER_CATEGORY} items")
                break
            seen.add(text.casefold())
            items.append(RecommendationItem(text=text, section_ids=ids))
        kept[category] = items
    if not any(kept.values()):
        raise RecommendationsError(
            f"{_MALFORMED} no recommendation that cites a report section",
            reason="no_traceable_recommendations",
        )
    return Recommendations(**kept), problems


def make_recommendations_node(llm: BaseChatModel | None = None):
    """Recommendations node bound to `llm`.

    The default is `get_llm(temperature=0)`, created when the node runs.
    """

    def recommendations(state: AnalysisState) -> dict[str, Any]:
        report = state["report"]
        model = llm
        if model is None:
            from core.llm import get_llm  # here so importing this module needs no API key

            model = get_llm(temperature=0)

        prompt = build_prompt(report, state.get("section_sentiments"), state.get("overall_sentiment"))
        result, problems = clean_draft(_ask(model, prompt), report)
        update: dict[str, Any] = {"recommendations": result}
        if problems:
            update["errors"] = [ErrorRecord(node=NODE_NAME, message=m) for m in problems]
        return update

    return recommendations


recommendations = make_recommendations_node()


def render_recommendations(recs: Recommendations, report: Report) -> str:
    """Markdown: one heading per non-empty list, each item followed by the section titles it rests on."""
    titles = {s.id: s.title for s in report.sections}
    blocks = []
    for category in CATEGORIES:
        items = getattr(recs, category)
        if not items:
            continue
        lines = [f"### {CATEGORY_TITLES[category]}"]
        for item in items:
            refs = ", ".join(escape_markdown(titles.get(sid, sid)) for sid in item.section_ids)
            lines.append(f"- {escape_markdown(item.text)} _(sections: {refs})_")
        blocks.append("\n".join(lines))
    return "\n\n".join(blocks)
