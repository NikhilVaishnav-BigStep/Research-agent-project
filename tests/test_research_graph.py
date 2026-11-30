import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph

from agents.research.graph import NODE_ORDER, build_research_graph
from agents.research.state import ErrorRecord, Feedback, Outline, OutlineSection, ResearchState, new_research_state
from core.models import Section, SectionStatus


def two_section_planner(state):
    outline = Outline(
        topic=state["topic"],
        sections=[OutlineSection(title="Background"), OutlineSection(title="Policy")],
    )
    return {"outline": outline, "sections": outline.to_sections()}


def test_graph_compiles_and_runs_end_to_end_with_stubs():
    result = build_research_graph().invoke(new_research_state("EVs in India"))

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
    with pytest.raises(ValueError):
        build_research_graph({"plannr": lambda s: {}})


def test_one_section_can_be_updated_on_its_own():
    """On a saved thread, updating one section leaves the others unchanged."""
    graph = build_research_graph({"planner": two_section_planner}, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "t1"}}
    before = graph.invoke(new_research_state("EVs"), config)

    edited = before["sections"]["policy"].model_copy(update={"description": "Subsidies and FAME-II."})
    graph.update_state(config, {"sections": {"policy": edited}, "version": before["version"] + 1})
    after = graph.get_state(config).values

    assert after["sections"]["policy"].description == "Subsidies and FAME-II."
    assert after["sections"]["background"] == before["sections"]["background"]
    assert list(after["sections"]) == ["background", "policy"]
    assert after["version"] == before["version"] + 1


def test_replanning_replaces_old_sections():
    graph = build_research_graph({"planner": two_section_planner}, checkpointer=InMemorySaver())
    config = {"configurable": {"thread_id": "t1"}}
    graph.invoke(new_research_state("EVs"), config)

    # Default stub planner writes sections with Overwrite: no stale sections survive.
    replanned = build_research_graph(checkpointer=graph.checkpointer).invoke(new_research_state("EVs"), config)
    assert list(replanned["sections"]) == ["overview"]


def test_logs_accumulate_across_nodes():
    def search(state):
        return {"errors": [ErrorRecord(node="search", message="timeout")]}

    def reader(state):
        return {
            "errors": [ErrorRecord(node="reader", message="paywalled")],
            "feedback": [Feedback(instruction="add policy")],
        }

    result = build_research_graph({"search": search, "reader": reader}).invoke(new_research_state("t"))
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
