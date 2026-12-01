from datetime import datetime, timezone

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from langgraph.graph import END, START, StateGraph
from langgraph.types import RetryPolicy

from agents.research import stubs
from agents.research.graph import NODE_ORDER, build_research_graph
from agents.research.state import (
    ErrorRecord,
    Feedback,
    Outline,
    OutlineSection,
    ResearchState,
    checkpoint_serde,
    new_research_state,
)
from core.models import Claim, Section, SectionStatus, Source


# The real planner and writer call an LLM, and search the web.
NO_LLM = {
    "planner": stubs.planner,
    "search": stubs.search,
    "writer": stubs.writer,
    "verify": stubs.verify,  # the real verify needs an LLM for claims stubs.writer never writes
}


def two_section_planner(state):
    outline = Outline(
        topic=state["topic"],
        sections=[OutlineSection(title="Background"), OutlineSection(title="Policy")],
    )
    return {"outline": outline, "sections": outline.to_sections()}


def test_graph_compiles_and_runs_end_to_end_with_stubs():
    result = build_research_graph(NO_LLM).invoke(new_research_state("EVs in India"))

    assert result["outline"].topic == "EVs in India"
    assert list(result["sections"]) == ["overview"]
    assert result["sections"]["overview"].status == SectionStatus.VERIFIED
    assert result["version"] == 1
    assert result["errors"] == []


def test_nodes_run_in_order():
    seen = []

    def tracker(name):
        def node(state):
            seen.append(name)
            return {}

        return node

    build_research_graph({name: tracker(name) for name in NODE_ORDER}).invoke(new_research_state("t"))
    assert seen == list(NODE_ORDER)


def test_unknown_node_override_is_rejected():
    with pytest.raises(ValueError, match="plannr"):
        build_research_graph({"plannr": lambda s: {}})


def test_unknown_retry_policy_key_is_rejected():
    with pytest.raises(ValueError, match="retry_policies.*plannr"):
        build_research_graph(retry_policies={"plannr": RetryPolicy(max_attempts=2)})


def test_retry_policy_is_applied_to_its_node():
    calls = []

    def flaky_search(state):
        calls.append(1)
        if len(calls) == 1:
            raise ConnectionError("transient")
        return {}

    build_research_graph(
        {**NO_LLM, "search": flaky_search},
        retry_policies={"search": RetryPolicy(max_attempts=2, initial_interval=0, jitter=False)},
    ).invoke(new_research_state("t"))
    assert len(calls) == 2


def test_nodes_may_take_a_config_argument():
    seen = []

    def search(state, config):
        seen.append(config["configurable"]["thread_id"])
        return {}

    graph = build_research_graph(
        {**NO_LLM, "search": search}, checkpointer=InMemorySaver()
    )
    graph.invoke(new_research_state("t"), {"configurable": {"thread_id": "abc"}})
    assert seen == ["abc"]


def test_one_section_can_be_updated_on_its_own():
    """On a saved thread, updating one section leaves the others unchanged."""
    graph = build_research_graph(
        {"planner": two_section_planner}, checkpointer=InMemorySaver()
    )
    config = {"configurable": {"thread_id": "t1"}}
    before = graph.invoke(new_research_state("EVs"), config)

    edited = before["sections"]["policy"].model_copy(update={"description": "Subsidies and FAME-II."})
    graph.update_state(config, {"sections": {"policy": edited}, "version": 1})  # increment
    after = graph.get_state(config).values

    assert after["sections"]["policy"].description == "Subsidies and FAME-II."
    assert after["sections"]["background"] == before["sections"]["background"]
    assert list(after["sections"]) == ["background", "policy"]
    assert after["version"] == before["version"] + 1


def test_replanning_replaces_old_sections():
    graph = build_research_graph(
        {"planner": two_section_planner}, checkpointer=InMemorySaver()
    )
    config = {"configurable": {"thread_id": "t1"}}
    graph.invoke(new_research_state("EVs"), config)

    # The stub planner writes sections with Overwrite: no stale sections survive.
    replanned = build_research_graph(
        NO_LLM, checkpointer=graph.checkpointer
    ).invoke(
        new_research_state("EVs"), config
    )
    assert list(replanned["sections"]) == ["overview"]


def test_parallel_section_edits_both_bump_version():
    """Two nodes editing different sections in the same step: no edit or bump is lost."""

    def seed(state):
        return {"sections": {"a": Section(title="A"), "b": Section(title="B")}}

    def edit_a(state):
        edited = state["sections"]["a"].model_copy(update={"description": "new A"})
        return {"sections": {"a": edited}, "version": 1}

    def edit_b(state):
        edited = state["sections"]["b"].model_copy(update={"description": "new B"})
        return {"sections": {"b": edited}, "version": 1}

    builder = StateGraph(ResearchState)
    for name, fn in [("seed", seed), ("edit_a", edit_a), ("edit_b", edit_b)]:
        builder.add_node(name, fn)
    builder.add_edge(START, "seed")
    builder.add_edge("seed", "edit_a")
    builder.add_edge("seed", "edit_b")  # edit_a and edit_b run in the same step
    builder.add_edge("edit_a", END)
    builder.add_edge("edit_b", END)
    result = builder.compile().invoke(new_research_state("t"))

    assert result["version"] == 2
    assert result["sections"]["a"].description == "new A"
    assert result["sections"]["b"].description == "new B"


def test_state_with_models_survives_checkpoint_serialization():
    """Persistent savers (SQLite/Postgres) store state through the serializer;
    the pydantic models must round-trip without loss."""
    source = Source(
        url="https://example.com/ev",
        title="EV market",
        retrieved_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    section = Section(
        title="Market",
        description="Sales.",
        claims=[Claim(text="Sales grew.", source_ids=[source.id])],
        status=SectionStatus.DRAFTED,
    )
    state = new_research_state("EVs")
    state.update(
        outline=Outline(topic="EVs", sections=[OutlineSection(title="Market", subtopics=["2025 sales"])]),
        sections={section.id: section},
        sources={source.id: source},
        feedback=[Feedback(instruction="expand", section_id="market")],
        errors=[ErrorRecord(node="search", message="timeout")],
        version=3,
    )
    serde = checkpoint_serde()  # what SQLite/Postgres savers should be built with
    restored = serde.loads_typed(serde.dumps_typed(state))
    assert restored == state
    assert isinstance(restored["sections"]["market"], Section)
    assert restored["sections"]["market"].status is SectionStatus.DRAFTED


def test_checkpointed_run_with_sources_round_trips():
    """A full run on a checkpointer, with sources in state, reloads cleanly."""
    source = Source(url="https://example.com/ev", title="EV market")

    def search(state):
        return {"sources": {source.id: source}}

    checkpointer = InMemorySaver(serde=checkpoint_serde())
    graph = build_research_graph(
        {**NO_LLM, "search": search}, checkpointer=checkpointer
    )
    config = {"configurable": {"thread_id": "t1"}}
    graph.invoke(new_research_state("EVs"), config)
    saved = graph.get_state(config).values
    assert isinstance(saved["sources"][source.id], Source)
    assert isinstance(saved["sections"]["overview"], Section)
    assert saved["sources"][source.id] == source
    assert str(saved["sources"][source.id].url) == "https://example.com/ev"


def test_strict_serializer_needs_the_allowlist():
    """Why checkpoint_serde() exists: with LangGraph's strict msgpack mode (the future
    default), unlisted models silently come back as plain dicts."""
    outline = Outline(topic="t", sections=[OutlineSection(title="X")])
    state = {"section": Section(title="A"), "outline": outline}
    strict = JsonPlusSerializer(allowed_msgpack_modules=None)
    blob = strict.dumps_typed(state)

    assert isinstance(strict.loads_typed(blob)["section"], dict)
    restored = checkpoint_serde().loads_typed(blob)
    assert isinstance(restored["section"], Section) and isinstance(restored["outline"], Outline)


def test_logs_accumulate_across_nodes():
    def search(state):
        return {"errors": [ErrorRecord(node="search", message="timeout")]}

    def reader(state):
        return {
            "errors": [ErrorRecord(node="reader", message="paywalled")],
            "feedback": [Feedback(instruction="add policy")],
        }

    result = build_research_graph({**NO_LLM, "search": search, "reader": reader}).invoke(new_research_state("t"))
    assert [e.node for e in result["errors"]] == ["search", "reader"]
    assert [f.instruction for f in result["feedback"]] == ["add policy"]


def test_section_delete_with_none():
    builder = StateGraph(ResearchState)
    builder.add_node("seed", lambda s: {"sections": {"a": Section(title="A"), "b": Section(title="B")}})
    builder.add_node("drop", lambda s: {"sections": {"a": None}})
    builder.add_edge(START, "seed")
    builder.add_edge("seed", "drop")
    builder.add_edge("drop", END)
    assert list(builder.compile().invoke(new_research_state("t"))["sections"]) == ["b"]


def test_state_json_schema_builds():
    schema = build_research_graph().get_input_jsonschema()
    assert {"topic", "outline", "sections", "sources", "feedback", "version", "errors"} <= set(
        schema["properties"]
    )
