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
  by ID like the research state's `sections` (`None` deletes an entry). Each entry
  keeps `text_hash` (`section_hash()` of the text it was computed from), so a re-run
  within one invocation redoes only missing or edited sections and drops sections no
  longer in the report. A new invocation starts from `new_analysis_state`, which
  resets it (see there).
* `overall_sentiment`: the overall label and justification (T027), or None.
* `source_sentiments`: per-source sentiment (T028), keyed by `Source.id` for the
  sources the report cites, merged by ID like `section_sentiments`. Each entry keeps
  `text_hash` (`source_hash()` of the page text plus the model name and passage cap it
  was computed with), so a re-run redoes only new or changed sources (or all of them
  after a model switch) and drops sources the report no longer cites.
* `recommendations`: takeaways, opportunities, risks and next steps (T029), or None.
  Every item names the report sections it rests on; `Recommendations.check_sections`
  rejects IDs that are not written sections of the report, and the graph runs it on
  whatever the recommendations node returns.
* `errors`: append-only log of recoverable failures (`[<section id>] ...`).

Checkpointing: build checkpointers with `serde=checkpoint_serde()` from this module.
"""

import hashlib
from typing import Annotated, Literal

from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.types import Overwrite
from pydantic import BaseModel, ConfigDict, Field

# typing_extensions (not typing) so pydantic can build the graph's JSON schema on Python 3.11.
from typing_extensions import TypedDict

from agents.research.state import ErrorRecord, append_items, merge_by_id
from core.citations import strip_citations
from core.models import Report, Section, Source

SentimentLabel = Literal["positive", "neutral", "negative"]


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class SectionSentiment(_Model):
    """Sentiment of one report section."""

    section_id: str = Field(min_length=1)
    label: SentimentLabel
    justification: str = Field(min_length=1)
    text_hash: str = Field(
        default="",
        description="section_hash() of the analysed section; empty = unknown, so it is re-analysed.",
    )


def section_text(section: Section) -> str:
    """The section's claims as plain paragraphs, citation markers removed."""
    return "\n\n".join(strip_citations(c.text, c.source_ids) for c in section.claims)


def section_hash(section: Section) -> str:
    """sha256 hex of what the sentiment LLM reads for `section` (title + plain text).

    A stored `SectionSentiment.text_hash` that differs means the section was edited.
    """
    return hashlib.sha256(f"{section.title}\n\n{section_text(section)}".encode()).hexdigest()



class OverallSentiment(_Model):
    """Sentiment on the topic across the whole report."""

    label: SentimentLabel
    justification: str = Field(min_length=1)


class SentimentScores(_Model):
    """Probability of each label (a passage's, or the mean over a source's passages)."""

    negative: float = Field(ge=0, le=1)
    neutral: float = Field(ge=0, le=1)
    positive: float = Field(ge=0, le=1)

    def label(self) -> SentimentLabel:
        """The most likely label (ties go to neutral, then negative)."""
        order: tuple[SentimentLabel, ...] = ("neutral", "negative", "positive")
        return max(order, key=lambda name: getattr(self, name))


class SourceSentiment(_Model):
    """Sentiment of one cited source's text (T028), from a local classifier model.

    The source's page text is split into passages; each passage is classified, and the
    source's `scores` are the mean over its passages, `label` their most likely label.
    """

    source_id: str = Field(min_length=1)
    label: SentimentLabel
    scores: SentimentScores
    passages: int = Field(ge=1, description="Number of passages classified.")
    passage_labels: dict[SentimentLabel, int] = Field(
        default_factory=dict, description="How many passages got each label."
    )
    model: str = Field(default="", description="The classifier model that produced this result.")
    text_hash: str = Field(
        default="",
        description="source_hash() of the classified text and settings; empty = unknown, so it is re-analysed.",
    )


def source_hash(source: Source, settings_key: str = "") -> str:
    """sha256 hex of what decides a source's result: its page text plus `settings_key`
    (the model name and passage cap). It differs when the page text changed or the
    source would be classified differently, e.g. after switching `HF_SENTIMENT_MODEL`."""
    return hashlib.sha256(f"{settings_key}\n{source.content}".encode()).hexdigest()


class RecommendationItem(_Model):
    """One recommendation, traceable to the report sections it rests on."""

    text: str = Field(min_length=1)
    section_ids: list[str] = Field(min_length=1, description="Report sections this item is based on.")


class Recommendations(_Model):
    """Key takeaways, opportunities, risks and suggested next steps (T029)."""

    takeaways: list[RecommendationItem] = Field(default_factory=list)
    opportunities: list[RecommendationItem] = Field(default_factory=list)
    risks: list[RecommendationItem] = Field(default_factory=list)
    next_steps: list[RecommendationItem] = Field(default_factory=list)

    def items(self) -> list[RecommendationItem]:
        return [*self.takeaways, *self.opportunities, *self.risks, *self.next_steps]

    def check_sections(self, report: Report) -> "Recommendations":
        """Return self if every item cites written sections of `report`.

        Raises:
            ValueError: An item names a section ID the report has no written section for.
        """
        known = {s.id for s in report.sections if s.claims}
        unknown = sorted({i for item in self.items() for i in item.section_ids} - known)
        if unknown:
            raise ValueError(f"recommendations cite section(s) not in the report: {unknown}")
        return self


class AnalysisState(TypedDict):
    """State shared by every node of the analysis graph."""

    report: Report
    section_sentiments: Annotated[dict[str, SectionSentiment], merge_by_id]
    overall_sentiment: OverallSentiment | None
    source_sentiments: Annotated[dict[str, SourceSentiment], merge_by_id]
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
    (__name__, "SentimentScores"),
    (__name__, "SourceSentiment"),
)


def checkpoint_serde() -> JsonPlusSerializer:
    """Serializer for checkpointers that allows exactly the models in AnalysisState."""
    return JsonPlusSerializer(allowed_msgpack_modules=CHECKPOINT_TYPES)


def new_analysis_state(report: Report) -> AnalysisState:
    """The graph input for a fresh analysis of `report`. Always start a run from this.

    The reduced fields are wrapped in `Overwrite`, so a new run on a thread that already
    holds results (e.g. after a section edit) starts clean: without it `merge_by_id`
    would keep the sentiment of a section the edit removed, and `errors` would carry
    the previous run's log. Plain fields (`overall_sentiment`, `recommendations`) are
    replaced by `None` anyway. Read `.value` to inspect a wrapped field directly.

    Raises:
        ValueError: The report has no section with claims: there is nothing to analyse
            (e.g. a research run whose sections were never verified).
    """
    if not any(section.claims for section in report.sections):
        raise ValueError("the report has no written sections to analyse")
    return AnalysisState(
        report=report,
        section_sentiments=Overwrite({}),
        overall_sentiment=None,
        source_sentiments=Overwrite({}),
        recommendations=None,
        errors=Overwrite([]),
    )
