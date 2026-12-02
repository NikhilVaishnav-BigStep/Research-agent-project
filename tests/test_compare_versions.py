"""Version A vs B (T045): the with/without-verify graphs and the comparison report. Offline."""

import re

import pytest
from langchain_core.runnables import RunnableLambda
from langgraph.types import Overwrite

from agents.research import stubs
from agents.research.compile import compile_report
from agents.research.state import Outline, OutlineSection, SectionSources, new_research_state
from agents.research.verify import ClaimVerdict, SourceVerdict, VerifyJudgement, make_verify_node
from core.models import Claim, Section, SectionStatus, Source
from eval import compare as cmp
from eval.citation_metrics import CitationMetrics, CitationValidityScore, GroundednessScore
from eval.report_metrics import CoverageScore, DiversityScore, ReportMetrics, StructureScore
from eval.system_metrics import RunMetrics
from eval.versions import WITH_VERIFY, WITHOUT_VERIFY, research_graph, research_nodes, skip_verify

TOPIC = "EVs in India"
BAD = "WRONG"


# ------------------------------------------------------------------ the two versions


def planner(state):
    outline = Outline(topic=state["topic"], sections=[OutlineSection(title="Market"), OutlineSection(title="Policy")])
    return {"outline": outline, "sections": Overwrite(outline.to_sections())}


def search(state):
    sources = {f"S{i}": Source(id=f"S{i}", url=f"https://news.test/{i}", title=f"S{i}", content="Text.") for i in (1, 2)}
    entries = {"market": SectionSources(source_ids=["S1"]), "policy": SectionSources(source_ids=["S2"])}
    return {"sources": sources, "section_sources": entries}


def writer(state):
    """One supported and one unsupported (BAD) claim per planned section."""
    drafted = {}
    for sid, section in state["sections"].items():
        if section.status != SectionStatus.PLANNED:
            continue
        src = state["section_sources"][sid].source_ids[0]
        claims = [Claim(text=f"{section.title} fact [{src}].", source_ids=[src]),
                  Claim(text=f"{section.title} {BAD} figure [{src}].", source_ids=[src])]
        drafted[sid] = section.model_copy(update={"claims": claims, "status": SectionStatus.DRAFTED})
    return {"sections": drafted, "version": 1} if drafted else {}


class VerifyLLM:
    def __init__(self):
        self.calls = 0

    def with_structured_output(self, schema):
        def run(messages):
            self.calls += 1
            claims = re.findall(r'<claim number="(\d+)" cites="([^"]*)">(.*)</claim>', messages[1].content)
            return VerifyJudgement(claims=[
                ClaimVerdict(
                    claim_number=int(n),
                    sources=[SourceVerdict(source_id=c, supported=BAD not in t, reason="r")],
                    fully_supported=BAD not in t,
                    reason="r",
                )
                for n, c, t in claims
            ])

        return RunnableLambda(run)


def offline_nodes(verifier):
    return {
        "planner": planner,
        "search": search,
        "reader": stubs.reader,
        "writer": writer,
        "verify": make_verify_node(verifier),
    }


def report_texts(state):
    return [c.text for s in compile_report(state).sections for c in s.claims]


def test_with_verify_drops_unsupported_claims_and_without_verify_keeps_them():
    verifier = VerifyLLM()
    a = research_graph(WITH_VERIFY, offline_nodes(verifier)).invoke(new_research_state(TOPIC))
    assert verifier.calls == 2
    assert not any(BAD in t for t in report_texts(a))
    assert set(a["verification"]) == {"market", "policy"}

    verifier = VerifyLLM()
    b = research_graph(WITHOUT_VERIFY, offline_nodes(verifier)).invoke(new_research_state(TOPIC))
    assert verifier.calls == 0  # version B never calls verify
    assert sum(BAD in t for t in report_texts(b)) == 2  # unchecked claims reach the report
    assert b["verification"] == {} and b["rewrites"] == {}
    assert all(s.status == SectionStatus.VERIFIED for s in b["sections"].values())


def test_skip_verify_is_status_only():
    state = new_research_state(TOPIC)
    claims = [Claim(text="x [S1].", source_ids=["S1"])]
    state["sections"] = {
        "a": Section(title="A", claims=claims, status=SectionStatus.DRAFTED),
        "b": Section(title="B"),
    }
    update = skip_verify(state)
    assert set(update) == {"sections"}  # no version bump, no verdicts
    assert update["sections"]["a"].status == SectionStatus.VERIFIED and update["sections"]["a"].claims == claims
    assert skip_verify(new_research_state(TOPIC)) == {}


def test_version_nodes_win_over_overrides_and_unknown_versions_fail():
    overrides = {"verify": "mine", "planner": "p"}
    assert research_nodes(WITH_VERIFY, overrides) == overrides
    assert research_nodes(WITHOUT_VERIFY, overrides) == {"verify": skip_verify, "planner": "p"}
    with pytest.raises(ValueError, match="unknown version"):
        research_nodes("with-magic")


# ------------------------------------------------------------------ results rows


def test_metric_row_flattens_the_metric_objects():
    citation = CitationMetrics(
        topic=TOPIC,
        citation_validity=CitationValidityScore(score=0.8, valid=4, total=5, failing=[]),
        groundedness=GroundednessScore(score=0.75, hallucination_rate=0.25, grounded=3, total=4, failing=[]),
    )
    report = ReportMetrics(
        topic=TOPIC,
        coverage=CoverageScore(score=0.6, covered=3, total=5, aspects=[]),
        diversity=DiversityScore(score=0.9, cited_sources=5, unique_domains=4),
        structure=StructureScore(clarity=4, organization=4, flow=3, overall=3.67),
    )
    system = RunMetrics(run_id="r", latency_s=42.0, total_tokens=9000, cost_usd=None, llm_calls=7)
    row = cmp.metric_row(citation=citation, report=report, system=system)
    assert row["citation_validity"] == 0.8 and row["groundedness"] == 0.75 and row["hallucination_rate"] == 0.25
    assert (row["coverage"], row["source_diversity"], row["structure"]) == (0.6, 0.9, 3.67)
    assert (row["latency_s"], row["total_tokens"], row["cost_usd"], row["llm_calls"]) == (42.0, 9000.0, None, 7.0)
    assert set(row) <= set(cmp.METRICS)
    assert cmp.metric_row() == {}


# ------------------------------------------------------------------ comparing


def write_csv(path, rows, id_column="topic_id"):
    columns = [id_column] + sorted({k for r in rows for k in r if k != "id"})
    lines = [",".join(columns)]
    for r in rows:
        lines.append(",".join([r["id"]] + [str(r.get(c, "")) for c in columns[1:]]))
    path.write_text("\n".join(lines) + "\n")
    return path


A_ROWS = [
    {"id": "ev-india", "groundedness": 0.9, "citation_validity": 0.85, "coverage": 0.8, "hallucination_rate": 0.1,
     "total_tokens": 12000, "latency_s": 60, "llm_calls": 9, "custom_score": 3},
    {"id": "solar-kenya", "groundedness": 0.95, "citation_validity": 0.9, "coverage": 0.6, "hallucination_rate": 0.05,
     "total_tokens": 10000, "latency_s": 50, "llm_calls": 8, "custom_score": 5},
    {"id": "only-in-a", "groundedness": 0.1},
]
B_ROWS = [
    {"id": "ev-india", "groundedness": 0.6, "citation_validity": 0.7, "coverage": 0.8, "hallucination_rate": 0.4,
     "total_tokens": 8000, "latency_s": 40, "llm_calls": 5, "custom_score": 4},
    {"id": "solar-kenya", "groundedness": 0.7, "citation_validity": "", "coverage": 0.7, "hallucination_rate": 0.3,
     "total_tokens": 7000, "latency_s": 35, "llm_calls": 4, "custom_score": 4},
]


@pytest.fixture
def comparison(tmp_path):
    a = write_csv(tmp_path / "with-verify.csv", A_ROWS)
    b = write_csv(tmp_path / "without-verify.csv", B_ROWS, id_column="id")
    return cmp.compare_files(a, b, extra_metrics=["custom_score"], label_a="with verify", label_b="without verify")


def test_compare_covers_every_metric_over_shared_topics(comparison):
    assert comparison.topics == ["ev-india", "solar-kenya"] and comparison.only_a == ["only-in-a"]
    names = [m.name for m in comparison.metrics]
    assert names == ["citation_validity", "groundedness", "hallucination_rate", "coverage",
                     "latency_s", "total_tokens", "llm_calls", "custom_score"]  # known order, then the rest
    g = comparison.metric("groundedness")
    assert (round(g.mean_a, 3), round(g.mean_b, 3), g.topics, g.winner) == (0.925, 0.65, 2, "a")
    assert comparison.metric("hallucination_rate").winner == "a"  # lower is better
    assert comparison.metric("total_tokens").winner == "b"
    assert comparison.metric("coverage").winner == "b"  # 0.7 vs 0.75 mean
    cv = comparison.metric("citation_validity")  # B is missing it for one topic
    assert (cv.topics, cv.mean_a, cv.mean_b) == (1, 0.85, 0.7)
    custom = comparison.metric("custom_score")
    assert custom.better is None and custom.winner is None and custom.delta == 0


def test_findings_summarize_quality_and_cost(comparison):
    lines = cmp.findings(comparison)
    # Hallucination rate is 1 - groundedness: in the table, not counted twice here.
    assert lines[0] == (
        "Report quality: with verify is better on 2 of 3 metrics (Citation validity, Groundedness),"
        " without verify on 1 (Coverage)."
    )
    assert lines[1].startswith("Cost of with verify compared with without verify, per topic: latency per run +17.5 s")
    assert "total tokens +3,500 (+47%)" in lines[1]
    assert (
        "Groundedness: with verify 0.93 vs without verify 0.65 (+0.28, higher is better): with verify is better"
        " (per topic: with verify 2, without verify 0 of 2)." in lines
    )
    assert lines[-1].startswith("Not compared (results for one version only): with verify: only-in-a")


def test_report_has_a_row_for_every_metric_charts_and_findings(comparison):
    """Done when: comparison table for every metric; findings summarized."""
    md = cmp.render_markdown(comparison, title="Verify comparison")
    table = md.split("## Metrics")[1].split("##")[0]
    for m in comparison.metrics:
        assert f"| {m.label} |" in table
    assert md.count("```mermaid") == 2 and "xychart-beta" in md
    assert 'x-axis ["Citation validity", "Groundedness", "Coverage"]' in md
    assert "bar [0.850, 0.925, 0.700]" in md
    assert "| ev-india | 0.85 / 0.70 | 0.90 / 0.60 |" in md
    assert "## Findings" in md and "- Report quality: with verify is better" in md


def test_labels_are_escaped_in_tables_and_charts(tmp_path):
    a = write_csv(tmp_path / "a.csv", [{"id": 'x"|[y]', "groundedness": 0.5}])
    b = write_csv(tmp_path / "b.csv", [{"id": 'x"|[y]', "groundedness": 0.4}])
    md = cmp.render_markdown(cmp.compare_files(a, b, label_a="A|1", label_b="B"))
    assert "A: A\\|1" in md and "| x\"\\|[y] |" in md
    assert 'x-axis ["x | y"]' in md  # quotes and brackets can't break the chart


def test_bad_inputs_are_clear_errors(tmp_path):
    (tmp_path / "no-id.csv").write_text("score\n1\n")
    with pytest.raises(ValueError, match="no topic id column"):
        cmp.load_results(tmp_path / "no-id.csv")
    (tmp_path / "empty.csv").write_text("topic_id,score\n")
    with pytest.raises(ValueError, match="no result rows"):
        cmp.load_results(tmp_path / "empty.csv")
    with pytest.raises(ValueError, match="no topic in common"):
        cmp.compare({"a": {"x": 1.0}}, {"b": {"x": 1.0}})


def test_last_row_for_a_topic_counts(tmp_path):
    """A failed run and its rerun: the rerun counts, not an average of both."""
    path = write_csv(tmp_path / "r.csv", [{"id": "t", "groundedness": 0.4}, {"id": "t", "groundedness": 0.8}])
    assert cmp.load_results(path) == {"t": {"groundedness": 0.8}}


def test_bom_and_unnamed_columns_are_ignored(tmp_path):
    path = tmp_path / "excel.csv"
    path.write_text(",topic_id,groundedness\n0,t1,0.5\n", encoding="utf-8-sig")
    assert cmp.load_results(path) == {"t1": {"groundedness": 0.5}}
    path.write_text("Unnamed: 0,topic_id,groundedness\n0,t1,0.5\n")
    assert cmp.load_results(path) == {"t1": {"groundedness": 0.5}}


def test_metric_without_a_shared_topic_has_no_means_or_winner():
    c = cmp.compare({"t1": {"groundedness": 0.9}, "t2": {}}, {"t1": {}, "t2": {"groundedness": 0.1}})
    g = c.metric("groundedness")
    assert (g.mean_a, g.mean_b, g.delta, g.topics, g.winner) == (None, None, None, 0, None)
    md = cmp.render_markdown(c)
    assert "```mermaid" not in md  # nothing to chart: no zeros drawn for missing values
    assert "No metric with a known direction has values for both versions." in md


def test_per_topic_chart_leaves_out_topics_missing_a_value():
    c = cmp.compare(
        {"t1": {"groundedness": 0.9}, "t2": {"groundedness": 0.8}}, {"t1": {"groundedness": 0.5}, "t2": {}}
    )
    md = cmp.render_markdown(c)
    assert 'x-axis ["t1"]' in md and "bar [0.900]" in md and "line [0.500]" in md


def test_winner_needs_a_difference_that_shows():
    c = cmp.compare({"t": {"groundedness": 0.801, "llm_calls": 12.4}}, {"t": {"groundedness": 0.799, "llm_calls": 12.6}})
    assert c.metric("groundedness").winner == "tie"  # 0.80 vs 0.80
    assert c.metric("llm_calls").winner == "a"  # 12 vs 13 calls, fewer is better
    line = next(x for x in cmp.findings(c) if x.startswith("Groundedness"))
    assert "(±0.00, higher is better): no difference" in line


def test_empty_report_leaves_citation_metrics_blank():
    """An empty report's 0 hallucination rate must not count as a win."""
    empty = CitationMetrics(
        topic=TOPIC,
        citation_validity=CitationValidityScore(score=0.0, valid=0, total=0, failing=[]),
        groundedness=GroundednessScore(score=0.0, hallucination_rate=0.0, grounded=0, total=0, failing=[]),
    )
    row = cmp.metric_row(citation=empty)
    assert row == {"citation_validity": None, "groundedness": None, "hallucination_rate": None}


def test_run_version_tags_the_run_with_the_graph_it_built(monkeypatch):
    """Review (#48): the graph is always built from the version it is tagged with."""
    import eval.versions as versions

    seen = {}

    class Spy:
        def __init__(self, version, overrides):
            seen["built"] = (version, overrides)

        def invoke(self, state, config=None):
            seen.update(config)
            return state

    monkeypatch.setattr(versions, "research_graph", Spy)
    versions.run_version(WITHOUT_VERIFY, TOPIC, thread_id="eval-b-1", overrides={"planner": "p"})
    assert seen["built"] == (WITHOUT_VERIFY, {"planner": "p"})
    assert seen["metadata"]["version"] == WITHOUT_VERIFY and f"version:{WITHOUT_VERIFY}" in seen["tags"]
    assert seen["metadata"]["thread_id"] == "eval-b-1" and seen["metadata"]["module"] == "research"
    with pytest.raises(TypeError):
        versions.run_version(WITHOUT_VERIFY, TOPIC, graph=object())  # no way to pass a mismatched graph
    with pytest.raises(ValueError, match="unknown version"):
        versions.run_version("v1", TOPIC)


@pytest.mark.parametrize(
    ("a", "b", "delta", "winner"),
    [(0.804, 0.796, "±0.00", "tie"), (0.805, 0.804, "+0.01", "a"), (0.796, 0.804, "±0.00", "tie")],
)
def test_delta_and_winner_always_agree(a, b, delta, winner):
    """Review (#48): Δ is the difference of the shown means, like the winner."""
    c = cmp.compare({"t": {"groundedness": a}}, {"t": {"groundedness": b}})
    g = c.metric("groundedness")
    assert g.winner == winner
    line = next(x for x in cmp.findings(c) if x.startswith("Groundedness"))
    assert f"({delta}, higher is better)" in line
    row = next(r for r in cmp.render_markdown(c).splitlines() if r.startswith("| Groundedness |"))
    assert f"| {delta} |" in row


def test_non_metric_columns_are_ignored(tmp_path):
    """Review (#48): ids, attempts, seeds and index columns are not metrics."""
    path = tmp_path / "r.csv"
    path.write_text(",topic_id,id,attempt,seed,run,groundedness,custom\n0,t1,7,2,42,3,0.5,9\n")
    assert cmp.load_results(path) == {"t1": {"groundedness": 0.5}}
    assert cmp.load_results(path, extra_metrics=["custom"]) == {"t1": {"groundedness": 0.5, "custom": 9.0}}


def test_malformed_csv_is_a_clean_error(tmp_path, capsys):
    """Review (#48): a file the csv module rejects gives `error:` and exit 1, not a traceback."""
    import csv

    good = write_csv(tmp_path / "a.csv", A_ROWS)
    bad = tmp_path / "b.csv"
    bad.write_text("topic_id,groundedness\nev-india," + "x" * (csv.field_size_limit() + 1) + "\n")
    with pytest.raises(csv.Error):
        cmp.load_results(bad)
    assert cmp.main([str(good), str(bad), "--out", str(tmp_path / "o.md")]) == 1
    assert capsys.readouterr().err.startswith("error:")


def test_cli_works_without_docstrings():
    """Review (#48): `python -OO` strips docstrings; the CLI must not depend on them."""
    import subprocess
    import sys

    from core.config import PROJECT_ROOT

    done = subprocess.run(
        [sys.executable, "-OO", "-m", "eval.compare", "--help"], cwd=PROJECT_ROOT, capture_output=True, text=True
    )
    assert done.returncode == 0, done.stderr
    assert "Compare two system versions" in done.stdout
