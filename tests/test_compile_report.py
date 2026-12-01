from datetime import datetime, timezone

import pytest

from agents.research.compile import compile_report, ordered_sections, report_markdown
from agents.research.state import Outline, OutlineSection, new_research_state
from core.models import Claim, Section, SectionStatus, Source

WHEN = datetime(2026, 11, 30, tzinfo=timezone.utc)


def _source(sid: str, n: int) -> Source:
    return Source(id=sid, url=f"https://site{n}.example/page", title=f"Page {n}", retrieved_at=WHEN)


def _state():
    state = new_research_state("EVs in India")
    titles = ["Overview", "Market size", "Policy"]
    state["outline"] = Outline(topic=state["topic"], sections=[OutlineSection(title=t) for t in titles])
    # Stored out of outline order on purpose.
    state["sections"] = {
        "policy": Section(
            title="Policy",
            claims=[Claim(text="FAME II subsidies [S2].", source_ids=["S2"])],
            status=SectionStatus.VERIFIED,
        ),
        "market-size": Section(title="Market size"),  # PLANNED: unwritten
        "overview": Section(
            title="Overview",
            claims=[Claim(text="EV sales grew [S1, S2].", source_ids=["S1", "S2"])],
            status=SectionStatus.VERIFIED,
        ),
    }
    state["sources"] = {sid: _source(sid, n) for n, sid in enumerate(["S1", "S2", "S3"], start=1)}
    return state


def test_sections_follow_outline_order_and_skip_planned():
    report = compile_report(_state())
    assert [s.id for s in report.sections] == ["overview", "policy"]


def test_sections_missing_from_outline_come_last():
    state = _state()
    state["sections"]["extra"] = Section(
        title="Extra", claims=[Claim(text="X [S3].", source_ids=["S3"])], status=SectionStatus.VERIFIED
    )
    assert [s.id for s in ordered_sections(state)][-1] == "extra"
    assert compile_report(state).sections[-1].id == "extra"


def test_no_outline_keeps_state_order():
    state = _state()
    state["outline"] = None
    assert [s.id for s in compile_report(state).sections] == ["policy", "overview"]


def test_report_holds_only_cited_sources():
    report = compile_report(_state())
    assert set(report.sources) == {"S1", "S2"}  # S3 was found but never cited


def test_verified_section_without_claims_is_skipped():
    state = _state()
    state["sections"]["market-size"] = Section(title="Market size", status=SectionStatus.VERIFIED)
    assert "market-size" not in [s.id for s in compile_report(state).sections]


def test_unverified_drafted_section_is_skipped():
    """A DRAFTED section has not been checked (e.g. verify failed and will retry)."""
    state = _state()
    state["sections"]["market-size"] = Section(
        title="Market size",
        claims=[Claim(text="Unchecked [S3].", source_ids=["S3"])],
        status=SectionStatus.DRAFTED,
    )
    report = compile_report(state)
    assert [s.id for s in report.sections] == ["overview", "policy"]
    assert "S3" not in report.sources


def test_citation_of_unknown_source_raises():
    state = _state()
    del state["sources"]["S2"]
    with pytest.raises(ValueError, match="unknown source ids"):
        compile_report(state)


def test_report_markdown_end_to_end():
    md = report_markdown(_state())
    assert md == (
        "# EVs in India\n\n"
        "## Overview\n\n"
        "EV sales grew [1, 2].\n\n"
        "## Policy\n\n"
        "FAME II subsidies [2].\n\n"
        "## References\n\n"
        "1. [Page 1](https://site1.example/page) (site1.example), retrieved 2026-11-30\n"
        "2. [Page 2](https://site2.example/page) (site2.example), retrieved 2026-11-30\n"
    )


def test_empty_state_renders_placeholder():
    md = report_markdown(new_research_state("EVs in India"))
    assert md == "# EVs in India\n\n_No sections have been written yet._\n"
    assert "References" not in md
