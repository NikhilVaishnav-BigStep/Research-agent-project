"""Placeholder nodes so the analysis graph runs end to end before the real ones exist.

Replaced in the default graph by their tickets: sentiment (T027, done),
recommendations (T028). They make no LLM or network calls, so tests pass them as node
overrides to run the graph offline.
"""

from typing import Any

from agents.analysis.state import (
    AnalysisState,
    OverallSentiment,
    Recommendations,
    SectionSentiment,
    section_hash,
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


def recommendations(state: AnalysisState) -> dict[str, Any]:
    """No recommendations yet."""
    return {"recommendations": Recommendations()}
