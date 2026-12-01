from datetime import datetime, timezone

from core.markdown import escape_markdown, render_markdown
from core.models import Claim, Report, Section, SectionStatus, Source

WHEN = datetime(2026, 11, 30, tzinfo=timezone.utc)


def _src(sid: str, url: str = "", title: str = "") -> Source:
    return Source(
        id=sid, url=url or f"https://{sid.lower()}.example/a", title=title or sid, retrieved_at=WHEN
    )


def _report(*claims_by_section: list[Claim], sources: list[Source]) -> Report:
    sections = [
        Section(title=f"Section {n}", claims=claims, status=SectionStatus.DRAFTED)
        for n, claims in enumerate(claims_by_section, start=1)
    ]
    return Report(topic="Topic", sections=sections, sources={s.id: s for s in sources})


def _body_and_refs(md: str) -> tuple[str, list[str]]:
    body, _, refs = md.partition("## References\n\n")
    return body, refs.strip().splitlines()


def test_numbers_follow_first_citation_across_sections():
    report = _report(
        [Claim(text="A [S7].", source_ids=["S7"]), Claim(text="B [S2, S7].", source_ids=["S2", "S7"])],
        [Claim(text="C [S4, S2].", source_ids=["S4", "S2"])],
        sources=[_src("S2"), _src("S4"), _src("S7")],
    )
    body, refs = _body_and_refs(render_markdown(report))
    assert "A [1]." in body and "B [2, 1]." in body and "C [3, 2]." in body
    assert [r.split("](")[0] for r in refs] == ["1. [S7", "2. [S2", "3. [S4"]


def test_reference_list_holds_only_cited_sources():
    report = _report([Claim(text="A [S1].", source_ids=["S1"])], sources=[_src("S1"), _src("S2")])
    _, refs = _body_and_refs(render_markdown(report))
    assert len(refs) == 1 and refs[0].startswith("1. [S1](https://s1.example/a)")


def test_unbacked_marker_is_removed():
    # S9 is a real report source, but this claim does not list it: no backing, no marker.
    report = _report(
        [Claim(text="A [S1]. B [S9].", source_ids=["S1"]), Claim(text="Z [S9].", source_ids=["S9"])],
        sources=[_src("S1"), _src("S9")],
    )
    body, _ = _body_and_refs(render_markdown(report))
    assert "A [1]. B.\n" in body
    assert "Z [2]." in body  # S9 is numbered by its first *backed* citation


def test_cited_id_without_marker_is_appended():
    report = _report(
        [Claim(text="Plain sentence.", source_ids=["S1", "S2"])], sources=[_src("S1"), _src("S2")]
    )
    assert "Plain sentence. [1, 2]" in render_markdown(report)


def test_partially_marked_claim_appends_the_rest():
    report = _report(
        [Claim(text="Fact [S2].", source_ids=["S1", "S2"])], sources=[_src("S1"), _src("S2")]
    )
    body, refs = _body_and_refs(render_markdown(report))
    assert "Fact [1]. [2]" in body
    assert refs[0].startswith("1. [S2") and refs[1].startswith("2. [S1")


def test_claim_text_is_escaped():
    text = "Click [here](https://evil.example) <script>x</script> ![img](a.png) $5 *bold* # no [S1]."
    report = _report([Claim(text=text, source_ids=["S1"])], sources=[_src("S1")])
    body, _ = _body_and_refs(render_markdown(report))
    para = body.split("## Section 1\n\n")[1].strip()
    assert "](" not in para.replace("\\](", "")
    assert "<script>" not in para and "\\<script\\>" in para
    assert "\\$5" in para and "\\*bold\\*" in para and "\\#" in para
    assert para.endswith("no [1].")


def test_line_starts_cannot_become_lists_or_headings():
    assert escape_markdown("1. one") == "1\\. one"
    assert escape_markdown("- dash") == "\\- dash"
    assert escape_markdown("# head") == "\\# head"
    assert escape_markdown("multi\nline\n\n## x") == "multi line \\#\\# x"


def test_titles_and_topic_are_escaped():
    src = _src("S1", title="Evil](https://x.example) [link")
    report = Report(
        topic="# Topic <b>",
        sections=[Section(title="A | B", claims=[Claim(text="A [S1].", source_ids=["S1"])])],
        sources={"S1": src},
    )
    md = render_markdown(report)
    assert md.startswith("# \\# Topic \\<b\\>\n")
    assert "## A \\| B" in md
    assert "1. [Evil\\](https://x.example) \\[link](https://s1.example/a)" in md


def test_url_cannot_break_out_of_link():
    src = _src("S1", url="https://site.example/a_(b)/c d")
    report = _report([Claim(text="A [S1].", source_ids=["S1"])], sources=[src])
    _, refs = _body_and_refs(render_markdown(report))
    url = refs[0].split("](", 1)[1].split(") (", 1)[0]
    assert "(" not in url and ")" not in url and " " not in url
    assert "%28b%29" in url


def test_source_cited_twice_listed_once():
    report = _report(
        [Claim(text="A [S1].", source_ids=["S1"])],
        [Claim(text="B [S1].", source_ids=["S1"])],
        sources=[_src("S1")],
    )
    _, refs = _body_and_refs(render_markdown(report))
    assert len(refs) == 1
