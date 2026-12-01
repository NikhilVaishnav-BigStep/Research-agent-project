"""LangGraph state for the analysis agent (Module 2: sentiment & recommendations).

    from agents.research.compile import compile_report
    from agents.analysis.state import new_analysis_state

    state = new_analysis_state(compile_report(research_state))

The analysis graph is separate from the research graph (see agents/analysis/graph.py
for why). Its only input is a finished `core.models.Report`, which already carries
the verified sections, their cited claims and the sources, so the analysis never
needs the research run's working state (outline, search results, verification).

Fields:

* `report`: the finished report, read-only. Every result below points back into it
  by section ID, so recommendations stay traceable to report content (brief).
* `section_sentiments`: per-section sentiment (T027), keyed by `Section.id` and merged
  by ID like the research state's `sections`, so a re-run only redoes what is missing.
* `overall_sentiment`: the overall label and justification (T027), or None.
* `recommendations`: takeaways, opportunities, risks and next steps (T028), or None.
* `errors`: append-only log of recoverable failures (`[<section id>] ...`).

Checkpointing: build checkpointers with `serde=checkpoint_serde()` from this module.
"""

from typing import Annotated, Literal

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from pydantic import BaseModel, ConfigDict, Field

# typing_extensions (not typing) so pydantic can build the graph's JSON schema on Python 3.11.
from typing_extensions import TypedDict

from agents.research.state import ErrorRecord, append_items, merge_by_id
from core.models import Report

SentimentLabel = Literal["positive", "neutral", "negative"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SectionSentiment(_Model):
    """Sentiment of one report section."""

    section_id: str = Field(min_length=1)
    label: SentimentLabel
    justification: str = Field(min_length=1)


class OverallSentiment(_Model):
    """Sentiment on the topic across the whole report."""

    label: SentimentLabel
    justification: str = Field(min_length=1)


class RecommendationItem(_Model):
    """One recommendation, traceable to the report sections it rests on."""

    text: str = Field(min_length=1)
    section_ids: list[str] = Field(min_length=1, description="Report sections this item is based on.")


class Recommendations(_Model):
    """Key takeaways, opportunities, risks and suggested next steps (filled by T028)."""

    takeaways: list[RecommendationItem] = Field(default_factory=list)
    opportunities: list[RecommendationItem] = Field(default_factory=list)
    risks: list[RecommendationItem] = Field(default_factory=list)
    next_steps: list[RecommendationItem] = Field(default_factory=list)


class AnalysisState(TypedDict):
    """State shared by every node of the analysis graph."""

    report: Report
    section_sentiments: Annotated[dict[str, SectionSentiment], merge_by_id]
    overall_sentiment: OverallSentiment | None
    recommendations: Recommendations | None
    errors: Annotated[list[ErrorRecord], append_items]


# Every model type stored in AnalysisState (enums inside nested models are kept as enums).
CHECKPOINT_TYPES: tuple[tuple[str, str], ...] = (
    ("core.models", "Claim"),
    ("core.models", "Report"),
    ("core.models", "Section"),
    ("core.models", "SectionStatus"),
    ("core.models", "Source"),
    ("agents.research.state", "ErrorRecord"),
    (__name__, "OverallSentiment"),
    (__name__, "RecommendationItem"),
    (__name__, "Recommendations"),
    (__name__, "SectionSentiment"),
)


def checkpoint_serde() -> JsonPlusSerializer:
    """Serializer for checkpointers that allows exactly the models in AnalysisState."""
    return JsonPlusSerializer(allowed_msgpack_modules=CHECKPOINT_TYPES)


def new_analysis_state(report: Report) -> AnalysisState:
    """A fresh state for `report`. Always start a run from this.

    Raises:
        ValueError: The report has no section with claims: there is nothing to analyse
            (e.g. a research run whose sections were never verified).
    """
    if not any(section.claims for section in report.sections):
        raise ValueError("the report has no written sections to analyse")
    return AnalysisState(
        report=report,
        section_sentiments={},
        overall_sentiment=None,
        recommendations=None,
        errors=[],
    )
