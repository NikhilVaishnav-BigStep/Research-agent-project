"""Compile the research state into a `core.models.Report` (T011).

    from agents.research.compile import compile_report, report_markdown

    report = compile_report(state)     # Report: written sections in outline order
    text = report_markdown(state)      # the same, rendered as Markdown with references

* **Order:** sections follow the approved outline. Sections in state that are not in
  the outline (should not happen; the planner replaces `sections` with the outline)
  follow in state order, so nothing written is silently lost.
* **Only verified sections:** a section reaches the report only once verify (T014)
  has checked its claims (`VERIFIED`, with claims). `PLANNED` sections are unwritten
  and `DRAFTED` ones are unchecked (e.g. verify failed and will retry), so both are
  left out, never shown as empty or unchecked text.
* **Only cited sources:** the report holds exactly the sources its claims cite.
  A claim citing an ID missing from `state["sources"]` makes `Report` raise
  `ValueError`: that is a bug upstream, and a report must never show a citation it
  cannot back with a real source.

This is a pure function of the state, not a graph node: callers (API, UI, eval)
compile on demand, so a section edit never leaves a stale report behind in state.
"""

from agents.research.state import ResearchState
from core.markdown import render_markdown
from core.models import Report, Section, SectionStatus


def ordered_sections(state: ResearchState) -> list[Section]:
    """Every section in state, in outline order (sections not in the outline last)."""
    sections = state.get("sections") or {}
    outline = state.get("outline")
    order = [s.id for s in outline.sections] if outline else []
    order += [sid for sid in sections if sid not in order]
    return [sections[sid] for sid in order if sid in sections]


def compile_report(state: ResearchState) -> Report:
    """The report so far: verified sections in outline order, cited sources only."""
    written = [
        s for s in ordered_sections(state) if s.status == SectionStatus.VERIFIED and s.claims
    ]
    sources = state.get("sources") or {}
    cited = dict.fromkeys(sid for s in written for sid in s.source_ids)
    # An unknown ID is left out here and reported by Report's integrity check.
    held = {sid: sources[sid] for sid in cited if sid in sources}
    return Report(topic=state["topic"], sections=written, sources=held)


def report_markdown(state: ResearchState) -> str:
    """`compile_report(state)` rendered as Markdown (see core/markdown.py)."""
    return render_markdown(compile_report(state))
