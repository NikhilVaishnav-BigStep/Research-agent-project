import pytest
from pydantic import ValidationError

from core.models import Claim, Report, Section, SectionStatus, Source, make_source_id


def src(url="https://www.example.com/a", title="A"):
    return Source(url=url, title=title)


def test_source_id_is_derived_and_stable():
    a = src("https://WWW.Example.com/page/#intro")
    b = src("https://www.example.com/page")
    assert a.id == b.id == make_source_id("https://www.example.com/page")
    assert a.id.startswith("src_")
    assert a.domain == "example.com"


def test_source_rejects_invalid_url():
    with pytest.raises(ValidationError):
        Source(url="not a url", title="x")


def test_claim_requires_a_source():
    with pytest.raises(ValidationError):
        Claim(text="Unsupported fact.", source_ids=[])
    with pytest.raises(ValidationError):
        Claim(text="Unsupported fact.", source_ids=["  "])


def test_claim_dedupes_source_ids():
    assert Claim(text="x", source_ids=["s1", "s2", "s1"]).source_ids == ["s1", "s2"]


def test_section_id_from_title_and_source_ids():
    section = Section(
        title="Market Size & Growth",
        claims=[Claim(text="a", source_ids=["s2", "s1"]), Claim(text="b", source_ids=["s1", "s3"])],
    )
    assert section.id == "market-size-growth"
    assert section.status is SectionStatus.PLANNED
    assert section.source_ids == ["s2", "s1", "s3"]


def make_report():
    s1, s2 = src("https://a.com/1", "One"), src("https://b.com/2", "Two")
    sections = [
        Section(title="Intro", claims=[Claim(text="x", source_ids=[s2.id])]),
        Section(title="Policy", claims=[Claim(text="y", source_ids=[s1.id, s2.id])]),
    ]
    return Report(topic="EVs", sections=sections, sources={s1.id: s1, s2.id: s2}), s1, s2


def test_report_references_in_first_citation_order():
    report, s1, s2 = make_report()
    assert report.cited_source_ids == [s2.id, s1.id]
    assert report.references() == [s2, s1]


def test_report_rejects_unknown_source_ids():
    with pytest.raises(ValidationError, match="unknown source ids"):
        Report(topic="t", sections=[Section(title="S", claims=[Claim(text="x", source_ids=["src_fake"])])])


def test_report_rejects_mismatched_source_key_and_duplicate_sections():
    s = src()
    with pytest.raises(ValidationError, match="does not match"):
        Report(topic="t", sources={"wrong": s})
    with pytest.raises(ValidationError, match="duplicate section ids"):
        Report(topic="t", sections=[Section(title="A"), Section(title="a")])


def test_replace_section_updates_only_that_section():
    report, s1, _ = make_report()
    intro_before = report.get_section("intro")
    before = report.updated_at
    new_policy = Section(id="policy", title="Policy", claims=[Claim(text="z", source_ids=[s1.id])])
    report.replace_section(new_policy)
    assert report.get_section("policy").claims[0].text == "z"
    assert report.get_section("intro") is intro_before
    assert report.updated_at >= before


def test_replace_section_validates_citations_and_existence():
    report, _, _ = make_report()
    with pytest.raises(ValueError, match="unknown source ids"):
        report.replace_section(Section(id="intro", title="Intro", claims=[Claim(text="x", source_ids=["nope"])]))
    with pytest.raises(KeyError):
        report.replace_section(Section(title="Missing"))


def test_add_source_is_idempotent():
    report = Report(topic="t")
    s = src()
    assert report.add_source(s) == report.add_source(src()) == s.id
    assert len(report.sources) == 1


def test_report_json_round_trip():
    report, _, _ = make_report()
    assert Report.model_validate_json(report.model_dump_json()) == report
