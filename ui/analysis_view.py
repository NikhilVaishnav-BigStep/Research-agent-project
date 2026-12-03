"""Turn an `AnalysisResponse` into what the Analysis page shows (T030), free of Streamlit.

    from ui.analysis_view import badge, section_rows, recommendation_cards, source_lines

    badge("positive")                 # ":green-badge[Positive]" (Streamlit Markdown badge)
    section_rows(analysis)            # [(title, label, justification)], report order
    recommendation_cards(analysis)    # [(heading, [(text, [section titles])])], non-empty only
    source_lines(analysis)            # one Markdown line per cited source, with its badge

Every text that came from the LLM or the web (titles, justifications, recommendation
texts) is returned raw; the page escapes it with `core.markdown.escape_markdown`, except
`source_lines`, which builds escaped Markdown itself (via `render_reference`).
"""

from api.schemas import AnalysisResponse
from core.markdown import escape_markdown, render_reference

BADGE_COLORS = {"positive": "green", "neutral": "gray", "negative": "red"}

RECOMMENDATION_HEADINGS = (
    ("takeaways", "Key takeaways"),
    ("opportunities", "Opportunities"),
    ("risks", "Risks"),
    ("next_steps", "Suggested next steps"),
)


def badge(label: str) -> str:
    """A Streamlit Markdown badge for a sentiment label (fixed text, nothing to escape)."""
    return f":{BADGE_COLORS.get(label, 'gray')}-badge[{label.capitalize()}]"


def _titles(analysis: AnalysisResponse) -> dict[str, str]:
    return {s.id: s.title for s in analysis.report.sections}


def section_rows(analysis: AnalysisResponse) -> list[tuple[str, str, str]]:
    """(section title, label, justification) for each analysed section, in report order."""
    titles = _titles(analysis)
    return [(titles.get(s.section_id, s.section_id), s.label, s.justification) for s in analysis.section_sentiments]


def recommendation_cards(analysis: AnalysisResponse) -> list[tuple[str, list[tuple[str, list[str]]]]]:
    """(heading, [(item text, titles of the sections it rests on)]) per non-empty category."""
    if analysis.recommendations is None:
        return []
    titles = _titles(analysis)
    cards = []
    for field, heading in RECOMMENDATION_HEADINGS:
        items = getattr(analysis.recommendations, field)
        if items:
            cards.append((heading, [(i.text, [titles.get(sid, sid) for sid in i.section_ids]) for i in items]))
    return cards


def source_lines(analysis: AnalysisResponse) -> list[str]:
    """One Markdown line per classified source: its reference entry (numbered like the
    report's reference list), badge, mean scores and passage count."""
    numbers = {s.id: n for n, s in enumerate(analysis.report.references(), start=1)}
    lines = []
    for result in analysis.source_sentiments:
        source = analysis.report.sources[result.source_id]
        s = result.scores
        lines.append(
            f"{render_reference(numbers[result.source_id], source)} {badge(result.label)}  \n"
            f"positive {s.positive:.2f} · neutral {s.neutral:.2f} · negative {s.negative:.2f}"
            f" · {result.passages} passage{'s' if result.passages != 1 else ''}"
        )
    return lines


def section_list(titles: list[str]) -> str:
    """Escaped, comma-separated section titles for a recommendation card."""
    return ", ".join(escape_markdown(t) for t in titles)
