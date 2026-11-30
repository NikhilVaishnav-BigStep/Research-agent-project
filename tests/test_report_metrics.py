import json

import pytest
from langchain_core.exceptions import OutputParserException
from langchain_core.runnables import RunnableLambda

from core.config import PROJECT_ROOT
from core.models import Claim, Report, Section, Source
from eval.report_metrics import (
    DOMAIN_SHARE_LIMIT,
    AspectVerdict,
    CoverageJudgement,
    ReportMetricsError,
    StructureJudgement,
    coverage,
    render_report,
    report_metrics,
    source_diversity,
    structure,
)

ASPECTS = ["Market size", "Key manufacturers", "Government policy"]


def make_report(urls=("https://a.com/1", "https://b.org/2", "https://c.net/3")):
    sources = [Source(url=u, title=f"Source {i}") for i, u in enumerate(urls)]
    claims = [Claim(text=f"Fact {i} about EVs.", source_ids=[s.id]) for i, s in enumerate(sources)]
    return Report(
        topic="EVs in India",
        sections=[Section(title="Market", claims=claims[:2]), Section(title="Outlook", claims=claims[2:])],
        sources={s.id: s for s in sources},
    )


class FakeJudge:
    """Stands in for a chat model: returns a scripted output per schema and records the messages."""

    def __init__(self, **outputs):
        self.outputs = outputs  # schema name -> output (or exception)
        self.calls: list = []

    def with_structured_output(self, schema):
        def run(messages):
            self.calls.append((schema.__name__, messages))
            out = self.outputs[schema.__name__]
            if isinstance(out, Exception):
                raise out
            return out

        return RunnableLambda(run)


def verdicts(*covered):
    return CoverageJudgement(verdicts=[
        AspectVerdict(aspect_number=i, covered=c, reason=f"reason {i}") for i, c in enumerate(covered, start=1)
    ])


STRUCTURE = StructureJudgement(clarity=4, organization=5, flow=3, rationale="Clear but list-like.")


# --- coverage ----------------------------------------------------------------------


def test_coverage_score_is_share_of_covered_aspects():
    judge = FakeJudge(CoverageJudgement=verdicts(True, False, True))
    result = coverage(make_report(), ASPECTS, judge)
    assert (result.covered, result.total) == (2, 3)
    assert result.score == pytest.approx(2 / 3)
    assert [a.aspect for a in result.aspects] == ASPECTS
    assert result.aspects[1].covered is False and result.aspects[1].reason == "reason 2"


def test_coverage_prompt_has_report_and_numbered_aspects():
    judge = FakeJudge(CoverageJudgement=verdicts(True, True, True))
    coverage(make_report(), ASPECTS, judge)
    (_, messages), = judge.calls
    system, human = messages
    assert "expected aspects" in system.content
    assert "<report>" in human.content and "Fact 0 about EVs." in human.content
    assert "1. Market size\n2. Key manufacturers\n3. Government policy" in human.content


def test_coverage_matches_verdicts_by_number_not_order():
    shuffled = CoverageJudgement(verdicts=list(reversed(verdicts(True, False, False).verdicts)))
    result = coverage(make_report(), ASPECTS, FakeJudge(CoverageJudgement=shuffled))
    assert [a.covered for a in result.aspects] == [True, False, False]


def test_coverage_accepts_dict_output():
    raw = verdicts(True, True, False).model_dump()
    assert coverage(make_report(), ASPECTS, FakeJudge(CoverageJudgement=raw)).covered == 2


def test_coverage_missing_verdict_raises():
    with pytest.raises(ReportMetricsError, match=r"aspect\(s\) \[3\]"):
        coverage(make_report(), ASPECTS, FakeJudge(CoverageJudgement=verdicts(True, True)))


def test_coverage_duplicate_verdict_raises():
    judgement = verdicts(True, True, True)
    judgement.verdicts.append(AspectVerdict(aspect_number=2, covered=False, reason="again"))
    with pytest.raises(ReportMetricsError, match=r"more than one verdict for aspect\(s\) \[2\]"):
        coverage(make_report(), ASPECTS, FakeJudge(CoverageJudgement=judgement))


@pytest.mark.parametrize("number", [0, 4, -1])
def test_coverage_unknown_aspect_number_raises(number):
    judgement = verdicts(True, True, True)
    judgement.verdicts.append(AspectVerdict(aspect_number=number, covered=True, reason="made up"))
    with pytest.raises(ReportMetricsError, match=rf"unknown aspect number\(s\) \[{number}\]"):
        coverage(make_report(), ASPECTS, FakeJudge(CoverageJudgement=judgement))


@pytest.mark.parametrize("bad", [None, OutputParserException("bad json"), {"verdicts": "nope"}])
def test_coverage_bad_judge_output_raises(bad):
    with pytest.raises(ReportMetricsError):
        coverage(make_report(), ASPECTS, FakeJudge(CoverageJudgement=bad))


def test_coverage_needs_aspects():
    with pytest.raises(ValueError):
        coverage(make_report(), [" ", ""], FakeJudge())


def test_coverage_works_with_test_set_aspects():
    case = json.loads((PROJECT_ROOT / "eval" / "test_set.json").read_text(encoding="utf-8"))["topics"][0]
    n = len(case["expected_aspects"])
    result = coverage(make_report(), case["expected_aspects"], FakeJudge(CoverageJudgement=verdicts(*[True] * n)))
    assert result.score == 1.0 and result.total == n


# --- source diversity --------------------------------------------------------------


def test_diversity_all_different_domains_is_1():
    d = source_diversity(make_report())
    assert d.score == 1.0
    assert (d.cited_sources, d.unique_domains) == (3, 3)
    assert d.top_domain_share == pytest.approx(1 / 3, abs=1e-4)
    assert d.over_concentrated is False


def test_diversity_single_domain_is_0():
    d = source_diversity(make_report(("https://www.a.com/1", "https://a.com/2", "https://a.com/3")))
    assert d.score == 0.0
    assert d.unique_domains == 1 and d.top_domain == "a.com" and d.top_domain_share == 1.0
    assert d.domains == {"a.com": 3}
    assert d.over_concentrated is True


def test_diversity_skewed_is_between():
    d = source_diversity(make_report(("https://a.com/1", "https://a.com/2", "https://b.com/3", "https://a.com/4")))
    assert 0 < d.score < 1
    assert d.top_domain == "a.com" and d.top_domain_share == 0.75
    assert d.over_concentrated is True


def test_diversity_flags_only_above_40_percent():
    assert DOMAIN_SHARE_LIMIT == 0.4
    at_limit = ("https://a.com/1", "https://a.com/2", "https://b.com/3", "https://c.com/4", "https://d.com/5")
    d = source_diversity(make_report(at_limit))  # a.com = 2/5 = 40%: not more than the limit
    assert d.top_domain_share == 0.4 and d.over_concentrated is False

    above = (*at_limit[:4], "https://a.com/5")  # a.com = 3/5 = 60%
    d = source_diversity(make_report(above))
    assert d.top_domain_share == 0.6 and d.over_concentrated is True


def test_diversity_ignores_uncited_sources():
    report = make_report()
    extra = Source(url="https://uncited.com/x", title="Uncited")
    report.add_source(extra)
    assert "uncited.com" not in source_diversity(report).domains


@pytest.mark.parametrize("urls", [(), ("https://a.com/1",)])
def test_diversity_fewer_than_two_sources_is_0(urls):
    d = source_diversity(make_report(urls))
    assert d.score == 0.0 and d.cited_sources == len(urls)
    assert d.over_concentrated is (len(urls) == 1)  # a single source is 100% one domain


# --- structure ---------------------------------------------------------------------


def test_structure_scores_and_overall():
    s = structure(make_report(), FakeJudge(StructureJudgement=STRUCTURE))
    assert (s.clarity, s.organization, s.flow) == (4, 5, 3)
    assert s.overall == 4.0
    assert s.rationale == "Clear but list-like."


def test_structure_out_of_range_score_raises():
    bad = {"clarity": 7, "organization": 3, "flow": 3, "rationale": "x"}
    with pytest.raises(ReportMetricsError):
        structure(make_report(), FakeJudge(StructureJudgement=bad))


# --- combined + rendering ----------------------------------------------------------


def test_report_metrics_runs_all_three_with_one_judge():
    judge = FakeJudge(CoverageJudgement=verdicts(True, True, False), StructureJudgement=STRUCTURE)
    m = report_metrics(make_report(), ASPECTS, judge)
    assert m.topic == "EVs in India"
    assert m.coverage.covered == 2 and m.diversity.score == 1.0 and m.structure.overall == 4.0
    assert [name for name, _ in judge.calls] == ["CoverageJudgement", "StructureJudgement"]


def test_render_report_lists_sections_in_order():
    report = make_report()
    report.sections.append(Section(title="Empty"))
    text = render_report(report)
    assert text.index("## Market") < text.index("## Outlook") < text.index("## Empty")
    assert "(no content)" in text
