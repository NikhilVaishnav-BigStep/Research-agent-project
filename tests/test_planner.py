import sqlite3

import pytest
from langchain_core.runnables import RunnableLambda
from langgraph.cache.memory import InMemoryCache
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Overwrite, RetryPolicy

from research_agent.cache import SqliteCache, normalize_text
from research_agent.graph import _retry_planner, build_research_graph
from research_agent.nodes.planner import (
    MAX_SECTIONS,
    PlannedSection,
    PlannerError,
    PlannerOutput,
    build_outline,
    make_planner_node,
)
from research_agent.state import ResearchState, new_research_state

FAST_RETRY = RetryPolicy(max_attempts=3, initial_interval=0, jitter=False, retry_on=_retry_planner)


def _plan(n: int = 3, tag: str = "") -> PlannerOutput:
    return PlannerOutput(
        sections=[
            PlannedSection(
                title=f"Section {i}{tag}",
                description=f"About part {i}.",
                subtopics=[f"q{i}a", f"q{i}b"],
            )
            for i in range(1, n + 1)
        ]
    )


class FakeLLM:
    """Stands in for a chat model. Each call pops the next scripted output
    (the last one repeats); exceptions are raised."""

    def __init__(self, *outputs):
        self.outputs = list(outputs) or [_plan()]
        self.calls: list = []

    def with_structured_output(self, schema):
        assert schema is PlannerOutput

        def run(messages):
            self.calls.append(messages)
            out = self.outputs.pop(0) if len(self.outputs) > 1 else self.outputs[0]
            if isinstance(out, Exception):
                raise out
            return out

        return RunnableLambda(run)


@pytest.fixture
def sqlite_path(tmp_path):
    return tmp_path / "cache.sqlite"


def _graph(llm, cache=None, model_id="fake", **kw):
    return build_research_graph(
        llm, model_id=model_id, cache=cache if cache is not None else InMemoryCache(),
        retry_policy=FAST_RETRY, **kw,
    )


# ---------------------------------------------------------------- outline


def test_build_outline_assigns_ids_and_cleans_output():
    raw = PlannerOutput(
        sections=[
            PlannedSection(title=" Background ", description=" Why. ", subtopics=["a", " A ", "", "b"]),
            PlannedSection(title="background", description="dup title", subtopics=["x"]),
            PlannedSection(title="  ", description="blank title", subtopics=["y"]),
            PlannedSection(title="No subtopics", description="dropped", subtopics=["", "  "]),
            PlannedSection(title="Policy", description="Rules.", subtopics=["subsidies"]),
        ]
    )
    outline = build_outline("EVs", raw)
    assert outline == {
        "topic": "EVs",
        "sections": [
            {"id": "s1", "title": "Background", "description": "Why.", "subtopics": ["a", "b"]},
            {"id": "s2", "title": "Policy", "description": "Rules.", "subtopics": ["subsidies"]},
        ],
    }


def test_build_outline_caps_sections():
    assert len(build_outline("t", _plan(MAX_SECTIONS + 3))["sections"]) == MAX_SECTIONS


def test_build_outline_rejects_empty_plan():
    with pytest.raises(PlannerError):
        build_outline("t", PlannerOutput(sections=[]))


# ---------------------------------------------------------------- node


def test_planner_node_writes_outline_and_planned_sections():
    llm = FakeLLM(_plan(2))
    update = make_planner_node(llm, model_id="fake")(new_research_state("Electric two-wheelers in India"))

    assert set(update) == {"outline", "sections"}
    assert [s["id"] for s in update["outline"]["sections"]] == ["s1", "s2"]
    assert isinstance(update["sections"], Overwrite)
    assert update["sections"].value["s2"] == {
        "id": "s2",
        "title": "Section 2",
        "description": "About part 2.",
        "subtopics": ["q2a", "q2b"],
        "status": "planned",
    }
    assert "Electric two-wheelers in India" in llm.calls[0][-1].content


def test_planner_node_accepts_dict_output():
    update = make_planner_node(FakeLLM(_plan(1).model_dump()), model_id="fake")(new_research_state("t"))
    assert update["outline"]["sections"][0]["title"] == "Section 1"


def test_planner_node_raises_planner_error_on_missing_output():
    with pytest.raises(PlannerError):
        make_planner_node(FakeLLM(None), model_id="fake")(new_research_state("t"))


def test_replanning_on_same_thread_drops_old_sections():
    llm = FakeLLM(_plan(5), _plan(2, tag="B"))
    graph = _graph(llm, checkpointer=InMemorySaver())
    cfg = {"configurable": {"thread_id": "1"}}

    graph.invoke(new_research_state("topic A"), cfg)
    out = graph.invoke(new_research_state("topic B"), cfg)

    assert list(out["sections"]) == ["s1", "s2"]
    assert out["sections"]["s1"]["title"] == "Section 1B"


# ---------------------------------------------------------------- caching


def test_repeat_topic_is_served_from_cache():
    llm = FakeLLM()
    graph = _graph(llm)

    graph.invoke(new_research_state("EV two-wheelers in India"))
    second = graph.invoke(new_research_state("  ev TWO-wheelers in india? "))
    assert len(llm.calls) == 1
    assert second["outline"]["topic"] == "ev TWO-wheelers in india?"  # current spelling, not cached one

    graph.invoke(new_research_state("Solar power in Africa"))
    assert len(llm.calls) == 2


def test_cache_hit_still_routes_through_current_graph():
    """A plan cached by an older graph must not replay that graph's routing."""
    cache = InMemoryCache()
    llm = FakeLLM()
    _graph(llm, cache=cache).invoke(new_research_state("t"))  # planner -> END

    ran = []
    builder = StateGraph(ResearchState)
    builder.add_node("planner", make_planner_node(llm, model_id="fake", cache=cache))
    builder.add_node("search", lambda s: ran.append("search") or {"version": 42})
    builder.add_edge(START, "planner")
    builder.add_edge("planner", "search")
    builder.add_edge("search", END)
    out = builder.compile().invoke(new_research_state("t"))

    assert len(llm.calls) == 1  # served from cache
    assert ran == ["search"] and out["version"] == 42


def test_cache_key_includes_model():
    cache = InMemoryCache()
    llm_a, llm_b = FakeLLM(), FakeLLM()
    _graph(llm_a, cache=cache, model_id="model-a").invoke(new_research_state("t"))
    _graph(llm_b, cache=cache, model_id="model-b").invoke(new_research_state("t"))
    assert len(llm_a.calls) == len(llm_b.calls) == 1


def test_llm_requires_model_id():
    with pytest.raises(ValueError):
        build_research_graph(FakeLLM(), cache=InMemoryCache())


def test_use_cache_false_always_calls_llm():
    llm = FakeLLM()
    graph = build_research_graph(llm, model_id="fake", use_cache=False, retry_policy=FAST_RETRY)
    graph.invoke(new_research_state("t"))
    graph.invoke(new_research_state("t"))
    assert len(llm.calls) == 2


def test_sqlite_cache_survives_a_new_process(sqlite_path):
    c1 = SqliteCache(sqlite_path)
    llm1 = FakeLLM()
    _graph(llm1, cache=c1).invoke(new_research_state("t"))
    c1.close()

    c2 = SqliteCache(sqlite_path)  # fresh object on the same file = restarted process
    llm2 = FakeLLM()
    out = _graph(llm2, cache=c2).invoke(new_research_state("t"))
    c2.close()

    assert len(llm1.calls) == 1 and len(llm2.calls) == 0
    assert out["sections"]["s1"]["status"] == "planned"


def test_locked_cache_file_does_not_fail_the_run(sqlite_path, caplog):
    cache = SqliteCache(sqlite_path, timeout=0.05)
    blocker = sqlite3.connect(sqlite_path)
    blocker.execute("BEGIN EXCLUSIVE")  # another process holds the write lock
    try:
        llm = FakeLLM()
        out = _graph(llm, cache=cache).invoke(new_research_state("t"))
        assert out["outline"] is not None and len(llm.calls) == 1
        assert "cache write failed" in caplog.text
    finally:
        blocker.rollback()
        blocker.close()
        cache.close()


# ---------------------------------------------------------------- failures & retries


def test_malformed_output_is_retried_then_cached():
    llm = FakeLLM(None, _plan())  # first answer unusable, second fine
    graph = _graph(llm)
    out = graph.invoke(new_research_state("t"))
    assert len(llm.calls) == 2 and out["outline"] is not None

    graph.invoke(new_research_state("t"))
    assert len(llm.calls) == 2  # the good plan was cached


def test_failed_plan_is_not_cached():
    llm = FakeLLM(ConnectionError("provider down"))
    graph = _graph(llm)
    with pytest.raises(ConnectionError):
        graph.invoke(new_research_state("t"))
    assert len(llm.calls) == 3  # transient errors are retried up to max_attempts

    llm.outputs = [_plan()]
    graph.invoke(new_research_state("t"))
    assert len(llm.calls) == 4  # nothing was cached from the failure
    graph.invoke(new_research_state("t"))
    assert len(llm.calls) == 4  # the success was


def test_non_transient_errors_are_not_retried():
    llm = FakeLLM(ValueError("bad request"))
    with pytest.raises(ValueError):
        _graph(llm).invoke(new_research_state("t"))
    assert len(llm.calls) == 1


# ---------------------------------------------------------------- cache backend


def test_sqlite_cache_expires_entries(sqlite_path):
    cache = SqliteCache(sqlite_path)
    try:
        cache.set({(("ns",), "live"): ({"v": 1}, 60), (("ns",), "dead"): ({"v": 2}, 0)})
        assert cache.get([(("ns",), "live"), (("ns",), "dead")]) == {(("ns",), "live"): {"v": 1}}
        cache.clear([("ns",)])
        assert cache.get([(("ns",), "live")]) == {}
    finally:
        cache.close()


def test_normalize_text():
    assert normalize_text("  EV   Two-Wheelers\nin India?! ") == "ev two-wheelers in india"
