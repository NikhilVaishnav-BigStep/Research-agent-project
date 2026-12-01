"""Placeholder nodes so the analysis graph runs end to end before the real ones exist.

Replaced in the default graph by their tickets: sentiment (T027, done), source
sentiment (T028, done), recommendations (T029). They make no LLM, model or network
calls, so tests pass them as node overrides to run the graph offline.
"""

from typing import Any

from agents.analysis.state import (
    AnalysisState,
    OverallSentiment,
    Recommendations,
    SectionSentiment,
    SentimentScores,
    SourceSentiment,
    section_hash,
    source_hash,
)

STUB_JUSTIFICATION = "Placeholder: sentiment analysis has not run."


def sentiment(state: AnalysisState) -> dict[str, Any]:
    """Every section and the report as a whole are `neutral`."""
    sections = {
        s.id: SectionSentiment(
            section_id=s.id, label="neutral", justification=STUB_JUSTIFICATION, text_hash=section_hash(s)
        )
        for s in state["report"].sections
        if s.claims
    }
    overall = OverallSentiment(label="neutral", justification=STUB_JUSTIFICATION)
    return {"section_sentiments": sections, "overall_sentiment": overall}


def source_sentiment(state: AnalysisState) -> dict[str, Any]:
    """Every cited source with page text is `neutral`, from one passage."""
    neutral = SentimentScores(negative=0.0, neutral=1.0, positive=0.0)
    sources = {
        s.id: SourceSentiment(
            source_id=s.id, label="neutral", scores=neutral, passages=1,
            passage_labels={"neutral": 1}, text_hash=source_hash(s),
        )
        for s in state["report"].references()
        if s.content.strip()
    }
    return {"source_sentiments": sources}


def recommendations(state: AnalysisState) -> dict[str, Any]:
    """No recommendations yet."""
    return {"recommendations": Recommendations()}
