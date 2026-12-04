"""Serve the web frontend (ui/) and the two read-only routes it needs to show a report.

    from api.web import install_web

    install_web(app, get_runs)

* `GET /research/{thread_id}/view`: the run's verified report as display data
  (`ReportView`): each paragraph is a list of text and citation segments, numbered like
  `core.markdown.render_markdown` numbers them (first use across the report, markers
  not backed by `Claim.source_ids` removed, unmarked cited IDs appended), plus the
  reference list. The page builds DOM nodes from it with `textContent`, so report text
  is never parsed as HTML or Markdown.
* `GET /research/{thread_id}/report.md`: the same report as a Markdown download
  (`render_markdown`).
* `/app/`: the static frontend (ui/index.html, css/, js/), same origin as the API, so
  the page needs no CORS and no API URL setting; `/` redirects there. It is mounted
  under its own prefix, not at `/`, so the API's own 404 and 405 answers stay as they are.

Only sections that passed verification count as the report (`verified_report`): a
section verify left `DRAFTED` is unchecked and is never shown.
"""

import re
from collections.abc import Callable
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field
from starlette.types import Scope

from api.errors import GET_ERRORS
from api.runs import ResearchRuns, RunNotFoundError
from api.schemas import RunResponse
from core.citations import marker_pattern
from core.config import PROJECT_ROOT
from core.markdown import render_markdown
from core.models import Claim, Report, SectionStatus

WEB_DIR: Path = PROJECT_ROOT / "ui"
WEB_PATH = "/app"

# The page loads only its own scripts, styles and images, and talks only to this API.
SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; img-src 'self' data:; object-src 'none'; base-uri 'none'; "
        "frame-ancestors 'none'; form-action 'self'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    # Always revalidate (ETag), so an updated frontend is picked up without a hard reload.
    "Cache-Control": "no-cache",
}


class CitationView(BaseModel):
    """One citation number in a paragraph and the source it opens."""

    number: int
    source_id: str
    title: str
    url: str


class SegmentView(BaseModel):
    """A piece of a paragraph: plain `text`, or a citation marker (`citations` non-empty)."""

    text: str = ""
    citations: list[CitationView] = Field(default_factory=list)


class SectionView(BaseModel):
    id: str
    title: str
    paragraphs: list[list[SegmentView]]


class ReferenceView(BaseModel):
    number: int
    source_id: str
    title: str
    url: str
    domain: str
    retrieved: str = Field(description="ISO date the source was fetched.")


class ReportView(BaseModel):
    """Returned by `GET /research/{thread_id}/view`. `sections` is empty until a section is verified."""

    thread_id: str
    topic: str
    version: int
    sections: list[SectionView]
    references: list[ReferenceView]


def verified_report(run: RunResponse) -> Report | None:
    """The run's report cut down to its verified sections with claims, or None if there are none."""
    if run.report is None:
        return None
    sections = [s for s in run.report.sections if s.status == SectionStatus.VERIFIED and s.claims]
    if not sections:
        return None
    # A subset of a valid report's sections: its citations are still held by `sources`.
    return run.report.model_copy(update={"sections": sections})


class _Numbering:
    """Citation numbers in order of first use (the rule `render_markdown` uses)."""

    def __init__(self, report: Report) -> None:
        self.order: list[str] = []
        self._report = report

    def cite(self, source_ids: list[str]) -> SegmentView:
        citations = []
        for sid in source_ids:
            if sid not in self.order:
                self.order.append(sid)
            source = self._report.sources[sid]
            citations.append(
                CitationView(number=self.order.index(sid) + 1, source_id=sid, title=source.title, url=str(source.url))
            )
        return SegmentView(citations=citations)


def _paragraph(claim: Claim, numbering: _Numbering) -> list[SegmentView]:
    """A claim as segments: text, and markers renumbered like `core.markdown.render_claim`."""
    backed = set(claim.source_ids)
    raw: list[str | list[str]] = []
    shown: list[str] = []
    pos = 0
    for match in marker_pattern(claim.source_ids).finditer(claim.text):
        raw.append(claim.text[pos : match.start()])
        pos = match.end()
        ids = [i for i in dict.fromkeys(x.strip() for x in match.group(1).split(",")) if i in backed]
        if ids:
            shown.extend(ids)
            raw.append(ids)
    raw.append(claim.text[pos:])
    missing = [i for i in claim.source_ids if i not in shown]
    if missing:
        raw.extend([" ", missing])

    segments: list[SegmentView] = []
    text = ""
    for part in raw:
        if isinstance(part, str):
            text += part  # texts around a removed marker join up
            continue
        if text:
            segments.append(SegmentView(text=text))
            text = ""
        segments.append(numbering.cite(part))
    if text:
        segments.append(SegmentView(text=text))

    # Whitespace: collapsed, none at the paragraph's ends, none before punctuation
    # (a removed marker leaves "grew ." behind).
    for segment in segments:
        if not segment.citations:
            segment.text = re.sub(r"\s+([.,;:])", r"\1", re.sub(r"\s+", " ", segment.text))
    texts = [s for s in segments if not s.citations]
    if texts and segments[0] is texts[0]:
        texts[0].text = texts[0].text.lstrip()
    if texts and segments[-1] is texts[-1]:
        texts[-1].text = texts[-1].text.rstrip()
    return [s for s in segments if s.citations or s.text]


def report_view(thread_id: str, run: RunResponse) -> ReportView:
    """Display data for the run's verified report (see module docstring)."""
    report = verified_report(run)
    if report is None:
        return ReportView(thread_id=thread_id, topic=run.topic, version=run.version, sections=[], references=[])
    numbering = _Numbering(report)
    sections = [
        SectionView(id=s.id, title=s.title, paragraphs=[_paragraph(c, numbering) for c in s.claims])
        for s in report.sections
    ]
    references = [
        ReferenceView(
            number=n,
            source_id=sid,
            title=report.sources[sid].title,
            url=str(report.sources[sid].url),
            domain=report.sources[sid].domain,
            retrieved=report.sources[sid].retrieved_at.date().isoformat(),
        )
        for n, sid in enumerate(numbering.order, start=1)
    ]
    return ReportView(
        thread_id=thread_id, topic=report.topic, version=run.version, sections=sections, references=references
    )


# ui/ is also a Python package, so only the frontend's own file types are served from it.
SERVED_SUFFIXES = {".html", ".css", ".js", ".svg"}


class _Frontend(StaticFiles):
    """The static frontend, with the page's security headers on every file."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        if Path(path).suffix not in SERVED_SUFFIXES and path not in ("", "."):
            raise HTTPException(status_code=404)
        response = await super().get_response(path, scope)
        response.headers.update(SECURITY_HEADERS)
        return response


def install_web(app: FastAPI, get_runs: Callable[[Request], ResearchRuns]) -> None:
    """Add the report-view and download routes, and serve the frontend under WEB_PATH."""
    def run_or_404(thread_id: str, request: Request) -> RunResponse:
        run = get_runs(request).get(thread_id)
        if run is None:
            raise RunNotFoundError(thread_id)
        return run

    @app.get("/research/{thread_id}/view", response_model=ReportView, responses=GET_ERRORS)
    async def view_report(thread_id: str, request: Request) -> ReportView:
        """The run's verified report as display data: paragraphs with numbered citations, and references."""
        return report_view(thread_id, run_or_404(thread_id, request))

    @app.get("/research/{thread_id}/report.md", responses=GET_ERRORS, response_class=Response)
    async def download_report(thread_id: str, request: Request) -> Response:
        """The run's verified report as a Markdown file."""
        report = verified_report(run_or_404(thread_id, request))
        if report is None:
            raise RunNotFoundError(thread_id)  # nothing verified yet: no report to download
        filename = "report-" + re.sub(r"[^A-Za-z0-9_-]", "_", thread_id) + ".md"
        return Response(
            render_markdown(report),
            media_type="text/markdown; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    @app.get("/", include_in_schema=False)
    async def open_frontend() -> RedirectResponse:
        return RedirectResponse(f"{WEB_PATH}/")

    app.mount(WEB_PATH, _Frontend(directory=WEB_DIR, html=True), name="web")
