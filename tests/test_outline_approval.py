"""Outline approval with interrupt() and the SQLite checkpointer; no LLM or network."""

import pytest
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command, Overwrite

from agents.research import stubs
from agents.research.approval import (
    INTERRUPT_TYPE,
    pending_outline_request,
    start_research,
    submit_outline_decision,
    thread_config,
)
from agents.research.checkpoint import get_checkpointer
from agents.research.graph import APPROVAL_NODE, build_research_graph, run_research
from agents.research.state import Outline, OutlineSection, checkpoint_serde, new_research_state
from core.config import PROJECT_ROOT, Settings, get_settings
from core.models import Section, SectionStatus

PLANNED_IDS = ["background", "market", "policy"]


def three_section_planner(state):
    outline = Outline(
        topic=state["topic"],
        sections=[
            OutlineSection(title="Background", description="History.", subtopics=["early EVs"]),
            OutlineSection(title="Market", description="Sales.", subtopics=["2025 sales"]),
            OutlineSection(title="Policy", description="Rules.", subtopics=["FAME-II"]),
        ],
    )
    return {"outline": outline, "sections": Overwrite(outline.to_sections())}


class SearchSpy:
    """Records what the first node after approval sees."""

    def __init__(self):
        self.seen: list[dict] = []

    def __call__(self, state):
        self.seen.append(
            {
                "outline_ids": [s.id for s in state["outline"].sections],
                "section_ids": list(state["sections"]),
            }
        )
        return {}


def make_graph(checkpointer=None, spy=None):
    # The real writer and verify need an LLM.
    nodes = {"planner": three_section_planner, "writer": stubs.writer, "verify": stubs.verify}
    if spy is not None:
        nodes["search"] = spy
    checkpointer = checkpointer or InMemorySaver(serde=checkpoint_serde())
    return build_research_graph(nodes, checkpointer=checkpointer, outline_approval=True)


# ---------------------------------------------------------------- pause


def test_run_pauses_after_planner_for_approval():
    spy = SearchSpy()
    graph = make_graph(spy=spy)
    result = start_research(graph, "EVs in India", "t1")

    (pending,) = result["__interrupt__"]
    assert pending.value["type"] == INTERRUPT_TYPE
    assert pending.value["topic"] == "EVs in India"
    assert [s["id"] for s in pending.value["outline"]["sections"]] == PLANNED_IDS
    assert spy.seen == []  # nothing after the planner has run
    assert graph.get_state(thread_config("t1")).next == (APPROVAL_NODE,)
    assert pending_outline_request(graph, "t1") == pending.value


def test_approving_continues_with_planned_outline():
    spy = SearchSpy()
    graph = make_graph(spy=spy)
    start_research(graph, "EVs", "t1")
    result = submit_outline_decision(graph, "t1")

    assert "__interrupt__" not in result
    assert spy.seen == [{"outline_ids": PLANNED_IDS, "section_ids": PLANNED_IDS}]
    assert all(s.status == SectionStatus.VERIFIED for s in result["sections"].values())
    assert pending_outline_request(graph, "t1") is None


# ---------------------------------------------------------------- edit


def test_edited_outline_is_used_for_rest_of_run():
    """Done when: an edited outline (add/remove/rename) is used for the rest of the run."""
    spy = SearchSpy()
    graph = make_graph(spy=spy)
    start_research(graph, "EVs", "t1")

    result = submit_outline_decision(
        graph,
        "t1",
        sections=[
            {"title": "Background", "description": "History.", "subtopics": ["early EVs"]},
            # renamed (new title -> new id)
            {"title": "Market Size", "description": "Sales and share.", "subtopics": ["sales"]},
            # "Policy" removed; "Charging Infrastructure" added
            OutlineSection(title="Charging Infrastructure", subtopics=["public chargers"]),
        ],
    )

    expected = ["background", "market-size", "charging-infrastructure"]
    assert spy.seen == [{"outline_ids": expected, "section_ids": expected}]
    assert list(result["sections"]) == expected
    assert all(s.status == SectionStatus.VERIFIED for s in result["sections"].values())
    assert [s.id for s in result["outline"].sections] == expected
    assert result["outline"].topic == "EVs"
    assert result["sections"]["market-size"].description == "Sales and share."


def test_edited_outline_is_searched_section_by_section():
    """The real search node (offline in tests) searches exactly the edited sections."""
    graph = make_graph()
    start_research(graph, "EVs", "t1")
    result = submit_outline_decision(
        graph, "t1", sections=[{"title": "Background", "subtopics": ["early EVs"]}, {"title": "Charging"}]
    )
    assert list(result["section_sources"]) == ["background", "charging"]
    assert result["section_sources"]["background"].queries[:2] == ["EVs Background", "early EVs"]
    assert result["section_sources"]["charging"].queries[:2] == ["EVs Charging", "EVs Charging overview"]


def test_rename_can_keep_section_id():
    graph = make_graph()
    start_research(graph, "EVs", "t1")
    result = submit_outline_decision(
        graph,
        "t1",
        sections=[{"id": "market", "title": "Market Size & Growth", "subtopics": ["sales"]}],
    )
    assert list(result["sections"]) == ["market"]
    assert result["sections"]["market"].title == "Market Size & Growth"


def test_reordering_is_kept():
    graph = make_graph()
    start_research(graph, "EVs", "t1")
    result = submit_outline_decision(
        graph, "t1", sections=[{"title": "Policy"}, {"title": "Background"}, {"title": "Market"}]
    )
    assert [s.id for s in result["outline"].sections] == ["policy", "background", "market"]


@pytest.mark.parametrize(
    "resume",
    [
        {"approve": True},  # no "decision"
        {"decision": "yes"},
        {"decision": "edit"},  # edit without sections
        {"decision": "edit", "sections": []},
        {"decision": "edit", "sections": [{"title": "A"}, {"title": "a"}]},  # duplicate ids
        {"decision": "edit", "sections": [{"title": "A", "unknown": 1}]},
        {"decision": "edit", "sections": [{"title": "  "}]},
        {"decision": "approve", "sections": [{"title": "X"}]},  # approve with sections
    ],
)
def test_invalid_decision_pauses_again_with_error(resume):
    spy = SearchSpy()
    graph = make_graph(spy=spy)
    start_research(graph, "EVs", "t1")

    result = graph.invoke(Command(resume=resume), thread_config("t1"))
    (pending,) = result["__interrupt__"]
    assert pending.value["error"]
    assert [s["id"] for s in pending.value["outline"]["sections"]] == PLANNED_IDS
    assert spy.seen == []

    # A valid decision afterwards still completes the run.
    final = submit_outline_decision(graph, "t1", sections=[{"title": "Only Section"}])
    assert list(final["sections"]) == ["only-section"]
    assert spy.seen[0]["section_ids"] == ["only-section"]


def test_empty_dict_resume_leaves_run_paused():
    """LangGraph reads `{}` as an (empty) interrupt-ID map, so nothing is resumed.
    This is why the contract always sends a `decision`."""
    graph = make_graph()
    start_research(graph, "EVs", "t1")
    graph.invoke(Command(resume={}), thread_config("t1"))
    assert pending_outline_request(graph, "t1") is not None


def test_threads_are_independent():
    graph = make_graph()
    start_research(graph, "Topic A", "a")
    start_research(graph, "Topic B", "b")
    submit_outline_decision(graph, "a", sections=[{"title": "Only A"}])

    assert pending_outline_request(graph, "a") is None
    assert pending_outline_request(graph, "b")["topic"] == "Topic B"


def test_approval_does_not_bump_version():
    graph = make_graph()
    start_research(graph, "EVs", "t1")
    result = submit_outline_decision(graph, "t1", sections=[{"title": "Market"}])
    assert result["version"] == 1  # only the writer stub bumped it


# ---------------------------------------------------------------- graph wiring


def test_no_approval_step_without_checkpointer():
    graph = build_research_graph({"planner": three_section_planner})
    result = graph.invoke(new_research_state("EVs"))
    assert "__interrupt__" not in result
    assert list(result["sections"]) == PLANNED_IDS


def test_approval_requires_a_checkpointer():
    with pytest.raises(ValueError, match="checkpointer"):
        build_research_graph({"planner": three_section_planner}, outline_approval=True)


def test_checkpointer_alone_does_not_pause():
    """Approval is opt-in: a checkpointer only adds persistence (review #1)."""
    graph = build_research_graph(
        {"planner": three_section_planner, "writer": stubs.writer, "verify": stubs.verify},
        checkpointer=InMemorySaver(),
    )
    result = graph.invoke(new_research_state("EVs"), thread_config("t1"))
    assert "__interrupt__" not in result
    assert all(s.status == SectionStatus.VERIFIED for s in result["sections"].values())
    assert graph.get_state(thread_config("t1")).next == ()


def test_run_research_completes_with_a_checkpointer():
    graph = build_research_graph(
        {"planner": three_section_planner, "writer": stubs.writer, "verify": stubs.verify},
        checkpointer=InMemorySaver(),
    )
    result = run_research("EVs", thread_id="t1", graph=graph)
    assert list(result["sections"]) == PLANNED_IDS


def test_run_research_fails_loudly_if_the_run_pauses():
    """A paused run must not look like a finished report (review #1)."""
    with pytest.raises(RuntimeError, match="paused for outline approval"):
        run_research("EVs", thread_id="t1", graph=make_graph())


# ---------------------------------------------------------------- SQLite checkpointer


def test_paused_run_resumes_from_sqlite_after_restart(tmp_path):
    db = tmp_path / "checkpoints.sqlite"

    first = get_checkpointer(db)
    try:
        start_research(make_graph(first), "EVs in India", "run-1")
    finally:
        first.conn.close()

    # A new connection on the same file stands in for a restarted process.
    second = get_checkpointer(db)
    try:
        spy = SearchSpy()
        graph = make_graph(second, spy=spy)
        assert pending_outline_request(graph, "run-1")["topic"] == "EVs in India"
        saved = graph.get_state(thread_config("run-1")).values
        assert isinstance(saved["outline"], Outline)  # models load back as models
        assert isinstance(saved["sections"]["market"], Section)

        result = submit_outline_decision(
            graph, "run-1", sections=[{"title": "Market"}, {"title": "Outlook"}]
        )
        assert list(result["sections"]) == ["market", "outlook"]
        assert spy.seen[0]["section_ids"] == ["market", "outlook"]
    finally:
        second.conn.close()


def test_get_checkpointer_uses_configured_path(tmp_path, monkeypatch):
    db = tmp_path / "nested" / "cp.sqlite"
    monkeypatch.setenv("CHECKPOINT_DB", str(db))
    saver = get_checkpointer(settings=get_settings())
    try:
        assert db.exists()
    finally:
        saver.conn.close()


@pytest.mark.parametrize("value", ["", ".", "  "])
def test_empty_checkpoint_db_falls_back_to_default(value):
    """`CHECKPOINT_DB=` in .env counts as unset, like the API keys (review #2)."""
    expected = PROJECT_ROOT / "data" / "checkpoints.sqlite"
    assert Settings(checkpoint_db=value).checkpoint_db_path() == expected


def test_empty_checkpoint_db_env_var_resolves_to_default(monkeypatch):
    monkeypatch.setenv("CHECKPOINT_DB", "")
    settings = get_settings()
    assert settings.checkpoint_db_path() == PROJECT_ROOT / "data" / "checkpoints.sqlite"


def test_relative_checkpoint_path_is_under_project_root():
    custom = Settings(checkpoint_db="data/x.sqlite")
    assert custom.checkpoint_db_path() == PROJECT_ROOT / "data" / "x.sqlite"
    assert Settings().checkpoint_db_path() == PROJECT_ROOT / "data" / "checkpoints.sqlite"


def test_thread_config_keeps_tracing_config_and_sets_thread_id():
    traced = {"tags": ["module:research"], "metadata": {"topic": "EVs"}, "configurable": {"thread_id": "old", "x": 1}}

    config = thread_config("t1", traced)

    assert config["configurable"] == {"thread_id": "t1", "x": 1}
    assert config["tags"] == ["module:research"] and config["metadata"] == {"topic": "EVs"}
    assert traced["configurable"]["thread_id"] == "old"  # caller's config not mutated
    assert thread_config("t2") == {"configurable": {"thread_id": "t2"}}
