"""Render a `core.models.Report` as Markdown with numbered citations (T011).

    from core.markdown import render_markdown

    print(render_markdown(report))

Output:

    # <topic>

    ## <section title>

    <claim text> [1]

    <claim text> [1, 2]

    ## References

    1. [<source title>](<url>) (<domain>), retrieved 2026-12-01
    2. ...

* **Numbering:** source IDs (`S4`, `src_...`) are replaced by numbers `[1]`, `[2, 3]`
  given in order of first citation across the whole report, so the reader sees 1, 2,
  3... and a source cited in two sections keeps one number.
* **Markers are backed by `Claim.source_ids`:** a marker citing an ID the claim does
  not list is removed (it has no backing). A cited ID without a marker in the text is
  appended at the end of the paragraph, so every citation is visible.
* **Reference list** = exactly the sources cited in the rendered text, in number order.
* **Clickable citations** (`link_citations=True`, used by the UI): each number in a
  marker links to its source, e.g. `\\[[1](https://...), [2](https://...)\\]`.
* **Escaping:** claim text, titles and the topic are plain text (CLAUDE.md), so
  Markdown/HTML characters in them are backslash-escaped. A source page or a model
  can't inject a link, image, heading, HTML or LaTeX (`$`) into the report. Link
  URLs come only from `Source.url` (validated http(s)) and have `(`, `)`, `<`, `>`
  and whitespace percent-encoded, so they can't end the link early.
"""

import re

from core.citations import marker_pattern
from core.models import Claim, Report, Source

REFERENCES_HEADING = "References"
EMPTY_REPORT = "_No sections have been written yet._"

# Characters with inline meaning in CommonMark/GFM (and `$`, which some renderers treat as math).
_INLINE_SPECIAL = re.compile(r"([\\`*_\[\]<>#|~&$])")
# Line starts that would turn a paragraph into a list item, heading or rule.
_LIST_START = re.compile(r"^(\d+)([.)])")
_URL_UNSAFE = {"(": "%28", ")": "%29", "<": "%3C", ">": "%3E", " ": "%20"}


def escape_markdown(text: str) -> str:
    """Plain text as one Markdown line: whitespace collapsed, special characters escaped."""
    text = _INLINE_SPECIAL.sub(r"\\\1", " ".join(text.split()))
    text = _LIST_START.sub(r"\1\\\2", text)
    return "\\" + text if text[:1] in {"-", "+", "="} else text


def _escape_inline(text: str) -> str:
    """Escape a fragment inside a line (line-start rules are applied to the whole line)."""
    return _INLINE_SPECIAL.sub(r"\\\1", text)


def _link_url(source: Source) -> str:
    url = str(source.url)
    for char, code in _URL_UNSAFE.items():
        url = url.replace(char, code)
    return "".join(c for c in url if not c.isspace())


class _Numbering:
    """Citation numbers in order of first use; with `urls`, each number links to its source."""

    def __init__(self, urls: dict[str, str] | None = None) -> None:
        self.order: list[str] = []
        self._numbers: dict[str, int] = {}
        self._urls = urls

    def __call__(self, source_id: str) -> int:
        if source_id not in self._numbers:
            self.order.append(source_id)
            self._numbers[source_id] = len(self.order)
        return self._numbers[source_id]

    def marker(self, ids: list[str]) -> str:
        if self._urls is None:
            return "[" + ", ".join(str(self(i)) for i in ids) + "]"
        # Outer brackets escaped so they stay literal text around the links.
        return "\\[" + ", ".join(f"[{self(i)}]({self._urls[i]})" for i in ids) + "\\]"


def render_claim(claim: Claim, numbering: _Numbering) -> str:
    """One paragraph: escaped text with markers renumbered (see module docstring)."""
    backed = set(claim.source_ids)
    parts: list[str] = []
    shown: list[str] = []
    pos = 0
    for match in marker_pattern(claim.source_ids).finditer(claim.text):
        parts.append(_escape_inline(claim.text[pos : match.start()]))
        pos = match.end()
        ids = [i for i in dict.fromkeys(x.strip() for x in match.group(1).split(",")) if i in backed]
        if ids:
            shown.extend(ids)
            parts.append(numbering.marker(ids))
    parts.append(_escape_inline(claim.text[pos:]))
    missing = [i for i in claim.source_ids if i not in shown]
    if missing:
        parts.append(" " + numbering.marker(missing))

    text = " ".join("".join(parts).split())
    text = re.sub(r"\s+([.,;:])", r"\1", text)  # tidy space left by a removed marker
    text = _LIST_START.sub(r"\1\\\2", text)
    return "\\" + text if text[:1] in {"-", "+", "="} else text


def render_reference(number: int, source: Source) -> str:
    title = escape_markdown(source.title)
    retrieved = source.retrieved_at.date().isoformat()
    domain = escape_markdown(source.domain)
    return f"{number}. [{title}]({_link_url(source)}) ({domain}), retrieved {retrieved}"


def render_markdown(report: Report, *, link_citations: bool = False) -> str:
    """The report as Markdown: title, sections in report order, then the reference list.

    With `link_citations=True`, every citation number links to its source's URL.
    """
    urls = {sid: _link_url(source) for sid, source in report.sources.items()} if link_citations else None
    numbering = _Numbering(urls)
    blocks = [f"# {escape_markdown(report.topic)}"]
    for section in report.sections:
        blocks.append(f"## {escape_markdown(section.title)}")
        blocks.extend(render_claim(claim, numbering) for claim in section.claims)
    if not report.sections:
        blocks.append(EMPTY_REPORT)
    if numbering.order:
        blocks.append(f"## {REFERENCES_HEADING}")
        blocks.append(
            "\n".join(
                render_reference(n, report.sources[sid])
                for n, sid in enumerate(numbering.order, start=1)
            )
        )
    return "\n\n".join(blocks) + "\n"
