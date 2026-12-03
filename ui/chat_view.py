"""What the Chat page shows for each answer (T037), free of Streamlit.

    from ui.chat_view import answer_markdown, citation_chips, not_found_note

    answer_markdown(reply.answer)                    # escaped answer text, [1] markers kept
    citation_chips(reply.citations, report.sources)  # one Markdown line per citation number
    not_found_note(reply.reason)                     # why the answer is "I don't know"

A chip line is `[n]` + the cited report section as a badge + its sources as links, e.g.
`**[1]** :blue-badge[Market overview] · [EV market report](https://example.com/ev)`.
Section titles and source titles come from the report and are escaped; URLs come from
`Source.url` (or the citation, if the report no longer holds the source) and are
percent-encoded like the report's reference list, so nothing in them can break out of
the link.
"""

from collections.abc import Mapping, Sequence

from core.markdown import escape_markdown
from core.models import Source
from kb.answer import Citation, NotFoundReason

_URL_UNSAFE = {"(": "%28", ")": "%29", "<": "%3C", ">": "%3E", " ": "%20", "[": "%5B", "]": "%5D"}

NOT_FOUND_NOTES: dict[str, str] = {
    "no_relevant_chunks": "Nothing in the report matched the question closely enough.",
    "not_in_passages": "The closest parts of the report don't answer this question.",
    "no_cited_paragraph": "The answer couldn't be backed by a citation, so it was withheld.",
}


def answer_markdown(text: str) -> str:
    """The answer as Markdown: plain text escaped, line breaks kept. Citation markers
    become `\\[1\\]` and so still read as [1]."""
    return "\n\n".join(escape_markdown(p) for p in text.split("\n") if p.strip())


def _link(title: str, url: str) -> str:
    safe_url = "".join(_URL_UNSAFE.get(c, c) for c in url if not c.isspace())
    return f"[{escape_markdown(title)}]({safe_url})"


def citation_chips(citations: Sequence[Citation], sources: Mapping[str, Source]) -> list[str]:
    """One Markdown line per citation: number, section badge, source links."""
    lines = []
    for citation in citations:
        links = []
        for source_id, url in zip(citation.source_ids, citation.source_urls, strict=False):
            source = sources.get(source_id)
            links.append(_link(source.title, str(source.url)) if source else _link(source_id, url))
        # escape_markdown also escapes "[" and "]", so the title can't close the badge early.
        line = f"**[{citation.number}]** :blue-badge[{escape_markdown(citation.section_title)}]"
        if links:
            line += " · " + " · ".join(links)
        lines.append(line)
    return lines


def not_found_note(reason: NotFoundReason | None) -> str:
    """A short explanation for an "I don't know" answer."""
    return NOT_FOUND_NOTES.get(reason or "", "The report doesn't cover that.")
