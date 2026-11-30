import pytest
from langgraph.graph import END, START, StateGraph
from langgraph.types import Overwrite

from research_agent.state import (
    ResearchState,
    Section,
    append_items,
    merge_by_id,
    new_research_state,
)


def _section(sid: str, title: str, content: str = "") -> Section:
    sec = Section(id=sid, title=title, description="", subtopics=[], status="planned")
    if content:
        sec["content"] = content
    return sec


def test_new_research_state_initialises_every_field():
    state = new_research_state("  EV two-wheelers in India  ")
    assert state == {
        "topic": "EV two-wheelers in India",
        "outline": None,
        "sections": {},
        "sources": {},
        "feedback": [],
        "version": 0,
        "errors": [],
    }


def test_new_research_state_rejects_blank_topic():
    with pytest.raises(ValueError):
        new_research_state("   ")


def test_merge_by_id_replaces_adds_and_deletes():
    left = {"a": 1, "b": 2}
    assert merge_by_id(left, {"b": 20, "c": 3}) == {"a": 1, "b": 20, "c": 3}
    assert merge_by_id(left, {"a": None}) == {"b": 2}
    assert merge_by_id(None, None) == {}
    assert left == {"a": 1, "b": 2}  # inputs are not mutated


def test_append_items_concatenates_and_tolerates_none():
    assert append_items([1], [2, 3]) == [1, 2, 3]
    assert append_items(None, [1]) == [1]
    assert append_items([1], None) == [1]


def test_logs_accumulate_across_nodes():
    def first(state: ResearchState):
        return {"errors": [{"node": "first", "message": "a"}], "feedback": [{"instruction": "x"}]}

    def second(state: ResearchState):
        return {"errors": [{"node": "second", "message": "b"}], "feedback": None}

    builder = StateGraph(ResearchState)
    builder.add_node("first", first)
    builder.add_node("second", second)
    builder.add_edge(START, "first")
    builder.add_edge("first", "second")
    builder.add_edge("second", END)
    out = builder.compile().invoke(new_research_state("t"))

    assert [e["node"] for e in out["errors"]] == ["first", "second"]
    assert out["feedback"] == [{"instruction": "x"}]


def test_overwrite_replaces_sections_wholesale():
    def plan_five(state: ResearchState):
        return {"sections": {f"s{i}": _section(f"s{i}", str(i)) for i in range(1, 6)}}

    def replan_two(state: ResearchState):
        return {"sections": Overwrite({"s1": _section("s1", "new")})}

    builder = StateGraph(ResearchState)
    builder.add_node("plan_five", plan_five)
    builder.add_node("replan_two", replan_two)
    builder.add_edge(START, "plan_five")
    builder.add_edge("plan_five", "replan_two")
    builder.add_edge("replan_two", END)
    out = builder.compile().invoke(new_research_state("t"))

    assert list(out["sections"]) == ["s1"]


def test_state_schema_builds_json_schema():
    builder = StateGraph(ResearchState)
    builder.add_node("noop", lambda s: {})
    builder.add_edge(START, "noop")
    schema = builder.compile().get_input_jsonschema()
    assert "sections" in schema["properties"]


def test_graph_updates_only_the_touched_section_and_appends_logs():
    def seed(state: ResearchState):
        return {
            "sections": {"s1": _section("s1", "Intro"), "s2": _section("s2", "Market")},
            "version": 1,
        }

    def rewrite_s2(state: ResearchState):
        updated = dict(state["sections"]["s2"], content="new text", status="drafted")
        return {
            "sections": {"s2": updated},
            "feedback": [{"instruction": "expand market", "section_id": "s2"}],
            "errors": [{"node": "rewrite_s2", "message": "one source timed out"}],
            "version": state["version"] + 1,
        }

    builder = StateGraph(ResearchState)
    builder.add_node("seed", seed)
    builder.add_node("rewrite_s2", rewrite_s2)
    builder.add_edge(START, "seed")
    builder.add_edge("seed", "rewrite_s2")
    builder.add_edge("rewrite_s2", END)
    graph = builder.compile()

    out = graph.invoke(new_research_state("topic"))

    assert out["sections"]["s1"] == _section("s1", "Intro")
    assert out["sections"]["s2"]["content"] == "new text"
    assert out["sections"]["s2"]["status"] == "drafted"
    assert out["feedback"] == [{"instruction": "expand market", "section_id": "s2"}]
    assert out["errors"] == [{"node": "rewrite_s2", "message": "one source timed out"}]
    assert out["version"] == 2
