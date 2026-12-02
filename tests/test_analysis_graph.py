"""Analysis graph (T026) tests: offline, stub nodes only."""

from datetime import datetime, timezone

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.types import Overwrite
from pydantic import ValidationError

from agents.analysis import graph as graph_module
from agents.analysis import stubs
from agents.analysis.graph import DEFAULT_NODES, NODE_ORDER, build_analysis_graph, run_analysis
from agents.analysis.recommendations import recommendations as real_recommendations
from agents.analysis.sentiment import sentiment as real_sentiment
from agents.analysis.source_sentiment import source_sentiment as real_source_sentiment
from agents.analysis.state import (
    OverallSentiment,
    RecommendationItem,
    Recommendations,
    SectionSentiment,
    checkpoint_serde,
    new_analysis_state,
)
from agents.research.compile import compile_report
from agents.research.state import ErrorRecord, Outline, OutlineSection, new_research_state
from core.models import Claim, Report, Section, SectionStatus, Source

WHEN = datetime(2026, 11, 30, tzinfo=timezone.utc)

# The real sentiment node needs an LLM; run the graph on the stubs.
NO_LLM = {"sentiment": stubs.sentiment, "recommendations": stubs.recommendations}


def make_report() -> Report:
    src = Source(id="S1", url="https://example.com/ev", title="EV market", content="text", retrieved_at=WHEN)
    sections = [
        Section(
            title="Market",
            claims=[Claim(text="Sales grew 40% [S1].", source_ids=["S1"])],
            status=SectionStatus.VERIFIED,
        ),
        Section(
            title="Risks",
            claims=[Claim(text="Charging is scarce [S1].", source_ids=["S1"])],
            status=SectionStatus.VERIFIED,
        ),
    ]
    return Report(topic="EVs in India", sections=sections, sources={"S1": src})


# ------------------------------------------------------------------------------ state


def test_new_analysis_state_sets_every_field():
    report = make_report()
    state = new_analysis_state(report)
    assert set(state) == {
        "report", "section_sentiments", "overall_sentiment", "source_sentiments", "recommendations", "errors"
    }
    assert state["report"] is report
    assert state["overall_sentiment"] is None and state["recommendations"] is None
    # Reduced fields are reset, not merged into an earlier run's values.
    assert isinstance(state["section_sentiments"], Overwrite) and state["section_sentiments"].value == {}
    assert isinstance(state["source_sentiments"], Overwrite) and state["source_sentiments"].value == {}
    assert isinstance(state["errors"], Overwrite) and state["errors"].value == []


def test_report_without_written_sections_is_rejected():
    with pytest.raises(ValueError, match="nothing|no written sections"):
        new_analysis_state(Report(topic="t"))
    with pytest.raises(ValueError):
        new_analysis_state(Report(topic="t", sections=[Section(title="Empty")]))


def test_recommendations_must_cite_written_report_sections():
    report = make_report()
    ok = Recommendations(takeaways=[RecommendationItem(text="Grow", section_ids=["market", "risks"])])
    assert ok.check_sections(report) is ok
    bad = Recommendations(
        risks=[RecommendationItem(text="Grid", section_ids=["risks"])],
        next_steps=[RecommendationItem(text="Lobby", section_ids=["policy", "market"])],
    )
    with pytest.raises(ValueError, match=r"\['policy'\]"):
        bad.check_sections(report)
    # A section without claims is not report content either.
    report.sections.append(Section(title="Empty"))
    with pytest.raises(ValueError, match="empty"):
        Recommendations(takeaways=[RecommendationItem(text="x", section_ids=["empty"])]).check_sections(report)


def test_models_validate_labels_and_justifications():
    with pytest.raises(ValidationError):
        SectionSentiment(section_id="a", label="mixed", justification="x")
    with pytest.raises(ValidationError):
        OverallSentiment(label="positive", justification="  ")
    with pytest.raises(ValidationError):
        RecommendationItem(text="Do X", section_ids=[])  # must be traceable to the report


def test_compile_report_feeds_the_analysis():
    """The research -> analysis hand-off is one compile_report call."""
    research = new_research_state("EVs in India")
    research["outline"] = Outline(topic="EVs in India", sections=[OutlineSection(title="Market")])
    research["sections"] = {
        "market": Section(
            title="Market",
            claims=[Claim(text="Sales grew [S1].", source_ids=["S1"])],
            status=SectionStatus.VERIFIED,
        )
    }
    research["sources"] = {"S1": Source(id="S1", url="https://example.com/a", title="A")}
    state = new_analysis_state(compile_report(research))
    assert [s.id for s in state["report"].sections] == ["market"]


# ------------------------------------------------------------------------------ graph


def test_graph_runs_end_to_end_with_stubs():
    report = make_report()
    result = build_analysis_graph(NO_LLM).invoke(new_analysis_state(report))
    assert set(result["section_sentiments"]) == {"market", "risks"}
    assert all(s.label == "neutral" for s in result["section_sentiments"].values())
    assert result["overall_sentiment"].label == "neutral"
    assert result["recommendations"] == Recommendations()
    assert result["report"] == report  # the input report is read, never changed


def test_nodes_run_in_order_and_can_be_overridden():
    order = []

    def tracker(name):
        def node(state):
            order.append(name)
            return {}

        return node

    build_analysis_graph({name: tracker(name) for name in NODE_ORDER}).invoke(new_analysis_state(make_report()))
    assert order == list(NODE_ORDER) == ["sentiment", "source_sentiment", "recommendations"]


def test_unknown_node_name_is_rejected():
    with pytest.raises(ValueError, match="unknown node"):
        build_analysis_graph({"sentimant": lambda s: {}})


def test_section_sentiments_merge_by_id():
    def first(state):
        return {"section_sentiments": {"market": SectionSentiment(section_id="market", label="positive", justification="a")}}

    def second(state):
        return {"section_sentiments": {"risks": SectionSentiment(section_id="risks", label="negative", justification="b")}}

    result = build_analysis_graph({"sentiment": first, "recommendations": second}).invoke(
        new_analysis_state(make_report())
    )
    assert {k: v.label for k, v in result["section_sentiments"].items()} == {"market": "positive", "risks": "negative"}


def test_default_nodes():
    assert DEFAULT_NODES == {
        "sentiment": real_sentiment,
        "source_sentiment": real_source_sentiment,
        "recommendations": real_recommendations,
    }


# ----------------------------------------------------------------- tracing & checkpoint


def test_run_analysis_tags_the_run():
    seen = {}

    class Spy:
        def invoke(self, state, config=None):
            seen.update(config)
            return state

    result = run_analysis(make_report(), thread_id="t-1", graph=Spy())
    assert seen["metadata"]["module"] == "analysis"
    assert seen["metadata"]["topic"] == "EVs in India"
    assert seen["metadata"]["thread_id"] == "t-1"
    assert "module:analysis" in seen["tags"]
    assert result["report"].topic == "EVs in India"


def test_run_analysis_rejects_an_empty_report():
    with pytest.raises(ValueError):
        run_analysis(Report(topic="t"))


def test_checkpointed_run_round_trips():
    checkpointer = InMemorySaver(serde=checkpoint_serde())
    graph = build_analysis_graph(NO_LLM, checkpointer=checkpointer)
    config = {"configurable": {"thread_id": "a1"}}
    graph.invoke(new_analysis_state(make_report()), config)
    saved = graph.get_state(config).values
    assert isinstance(saved["report"], Report)
    assert isinstance(saved["report"].sources["S1"], Source)
    assert isinstance(saved["section_sentiments"]["market"], SectionSentiment)
    assert isinstance(saved["overall_sentiment"], OverallSentiment)
    assert isinstance(saved["recommendations"], Recommendations)


def test_rerun_on_the_same_thread_drops_stale_results():
    """After an edit removes a section, its old sentiment and errors must not survive."""
    calls = []

    def sentiment(state):
        calls.append(dict(state["section_sentiments"]))
        sections = {
            s.id: SectionSentiment(section_id=s.id, label="positive", justification="ok")
            for s in state["report"].sections
        }
        return {"section_sentiments": sections, "errors": [ErrorRecord(node="sentiment", message="run")]}

    graph = build_analysis_graph(
        {"sentiment": sentiment, "recommendations": stubs.recommendations}, checkpointer=InMemorySaver()
    )
    config = {"configurable": {"thread_id": "same"}}
    graph.invoke(new_analysis_state(make_report()), config)

    edited = make_report()
    edited.sections = [s for s in edited.sections if s.id != "risks"]
    result = graph.invoke(new_analysis_state(edited), config)

    assert calls[1] == {}  # the second run starts clean
    assert set(result["section_sentiments"]) == {"market"}
    assert [e.message for e in result["errors"]] == ["run"]


def test_serde_round_trip_and_strict_mode_needs_the_allowlist():
    state = {**new_analysis_state(make_report()), "section_sentiments": {}, "errors": []}
    state["recommendations"] = Recommendations(risks=[RecommendationItem(text="Grid", section_ids=["risks"])])
    serde = checkpoint_serde()
    assert serde.loads_typed(serde.dumps_typed(state)) == state

    strict = JsonPlusSerializer(allowed_msgpack_modules=None)
    assert isinstance(strict.loads_typed(strict.dumps_typed(state))["recommendations"], dict)


def test_graph_module_documents_the_design_choice():
    assert "Why a separate graph" in graph_module.__doc__
